"""One recording SESSION: its own GStreamer pipeline (appsrc -> recorder fragment -> splitmuxsink),
its own sidecar, its own accounting -- opened by `activate`, finalized by `deactivate`, any number
of times per process.

Why a separate pipeline rather than a branch added to / removed from the capture tee: the main
pipeline (camsrc -> tee -> raw endpoint / preview, plus the transport appsrcs) is never touched by a
transition, so consumers never see a hiccup, and finalizing is exactly the process-shutdown sequence
scoped to one object -- stop feeding, EOS the appsrc, wait for THIS pipeline's EOS, NULL. A tee
branch can't do that: EOS on one branch is swallowed by the bin's EOS aggregation (the socket sinks
never EOS), so "did the muxer finalize?" would need probes inside splitmuxsink plus a blocking probe,
request-pad release and a bin removal in PLAYING -- machinery this repo has never needed.

Timing: the appsrc is `is-live=true` (PLAYING is NO_PREROLL, so start() never waits for a buffer) and
nothing downstream syncs to the clock -- splitmuxsink's filesink is sync=false, encoders / parsers /
the muxer never sync. Buffers carry the PROCESS PTS unchanged (a session opened an hour in starts at
PTS ~3600 s, which is what segment 00001 of every run already looks like); the sidecar header records
first_pts_ns and keeps the process base so the CSV<->mkv join stays exact. RULE: any sink ever added
to a session pipeline must be sync=false.

Threading: the feeders run on the SOURCE threads and read the pipeline's current session once per
frame. Closing rejects new pushes and wakes a blocked replay push with appsrc EOS BEFORE waiting
for the feed lock; the lock then joins any in-flight push and its sidecar accounting. A frame
cancelled by EOS is skipped (not a drop), and queued frames still drain. The bus watch runs on the
GLib main loop; a session ERROR is reported through on_error on the NEXT loop iteration (never
from inside the bus dispatch, so the close path may remove the watch), ends the session, and
leaves the process running -- a recorder that dies must not take the transport with it.
"""
from __future__ import annotations

import glob
import logging
import os
import threading
import time
from enum import Enum
from typing import Callable, Optional

import gi
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from .dropstats import DropStats
from .gst_frame import FramePayload, GstFrame
from .keyframe import is_sync_point, parse_caps_kind, stream_identity
from .sidecar import SidecarWriter

log = logging.getLogger(__name__)

# How long finish_close() waits for the session pipeline to drain to EOS (encoder flush + mux
# finalize). The same 5 s the process-level EOS drain (pipeline._force_quit) allows; both sit inside
# the supervisor's CORE_STOP_GRACE_S, which sits inside compose's stop_grace_period -- keep in step.
SESSION_DRAIN_S = 5.0


class PushResult(Enum):
    OK = "ok"              # accepted by the appsrc; a sidecar row was written
    DROPPED = "dropped"    # the recording feed could not take it (queue full / push != OK): a real loss
    SKIPPED = "skipped"    # not a loss: the session is closing, or waiting for a sync point


def _wrap_buffer(payload: FramePayload, pts: int, frame_id: int, tail=None):
    """One recorder buffer. `tail` (recorder.ChromaBlock) turns a luma plane into a whole NV12 frame by
    appending the shared chroma block as a second memory -- no copy of either here."""
    if isinstance(payload, GstFrame):
        buf = payload.to_buffer(pts, frame_id)
        return tail.tail(buf) if tail is not None else buf
    buf = Gst.Buffer.new_wrapped(payload)
    if tail is not None:
        buf = tail.tail(buf)
    buf.pts = pts
    buf.dts = Gst.CLOCK_TIME_NONE
    buf.offset = frame_id
    return buf


def _caps_from_string(caps_str: str):
    return Gst.Caps.from_string(caps_str)


def _blocking(appsrc) -> bool:
    """Whether the appsrc was built block=true. Read defensively: a real GstAppSrc always has the
    property; a test stub may not, and "unknown" must mean "enforce the bound" (the live-camera
    default), never a crash on the feed thread."""
    try:
        return bool(appsrc.get_property("block"))
    except Exception:   # noqa: BLE001
        return False


class RecordingSession:
    # NV12 feed (pipeline sets both before the first push): the chroma block appended to every frame,
    # and the exact size the frame in front of it must have. None = frames are pushed as they are.
    feed_tail = None
    feed_luma_bytes = 0
    # (session) -> None on the main loop: a stream-copied camera changed its parameter sets (pipeline
    # sets it). The muxer cannot follow that, so this session takes nothing more and a new one must open.
    on_format_change: Optional[Callable] = None

    def __init__(self, index: int, prefix: str, output_dir: str, description: str, *,
                 header_factory: Callable, encoded: bool = False,
                 on_error: Optional[Callable] = None, on_fragment: Optional[Callable] = None,
                 parse_launch=None, sidecar_factory=SidecarWriter):
        self.index = index
        self.prefix = prefix
        self.output_dir = output_dir
        self.description = description
        self.path_base = os.path.join(output_dir, prefix)
        self.sidecar = sidecar_factory(self.path_base)
        self._header_factory = header_factory     # (stamp, pts, session) -> SidecarHeader
        self._on_error = on_error                 # (session) -> None, on the main loop
        self._on_fragment = on_fragment           # (session) -> None, on the main loop: a file opened/closed
        self._open_fragment: Optional[str] = None  # the .mkv splitmuxsink is writing RIGHT NOW (None between)
        self._parse_launch = parse_launch or Gst.parse_launch
        self.lock = threading.Lock()
        self._close_lock = threading.Lock()       # serializes close calls without locking out EOS
        self._closing = False
        self.closed = False
        self._encoded = bool(encoded)
        self._await_key = self._encoded           # stream-copy: wait for a sync point before muxing
        self._caps_seen: Optional[str] = None     # the last caps string looked at (they rarely change)
        self._caps_kind = None                    # ... parsed for the sync-point check
        self._caps_applied: Optional[tuple] = None   # keyframe.stream_identity of what the muxer was given
        self._format_changed = False
        self._eos_seen = False
        self.frames = 0                           # pushed to the muxer (== sidecar rows)
        self.skipped_awaiting_keyframe = 0
        self.first_pts: Optional[int] = None
        self.first_stamp = None
        self.error: Optional[str] = None
        self.truncated = False
        self.segments: list = []
        self.drops_at_start: Optional[dict] = None
        self.started_unix_s: Optional[float] = None
        self.health_window = None                 # health.HealthWindow while open (pipeline sets it)
        self.health_summary: Optional[dict] = None   # its summary, written into the JSON at close
        self._pipeline = None
        self._appsrc = None
        self._bus = None

    # ---- lifecycle ---------------------------------------------------------
    def start(self, drops_now: dict) -> None:
        """Open the sidecar, build + PLAY the session pipeline. Raises on a build/state failure with
        everything already torn down (no half-open session)."""
        self.drops_at_start = dict(drops_now)
        self.sidecar.start()      # mkdir + writer thread BEFORE PLAYING: splitmuxsink creates no dirs
        try:
            self._pipeline = self._parse_launch(self.description)
            self._appsrc = self._pipeline.get_by_name("recsrc")
            if self._appsrc is None:
                raise RuntimeError("appsrc 'recsrc' not found in the session pipeline")
            self._bus = self._pipeline.get_bus()
            self._bus.add_signal_watch()
            self._bus.connect("message", self._on_bus)
            if self._pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
                raise RuntimeError("session pipeline refused to go PLAYING")
        except Exception:
            self._teardown_pipeline()
            self.sidecar.stop()
            raise
        self.started_unix_s = time.time()
        log.info("recording session %d open -> %s-*.mkv", self.index, self.path_base)

    def push(self, payload: FramePayload, pts: int, stamp, caps_str: Optional[str] = None) -> PushResult:
        """Feed one frame (source thread), keeping accepted frames and sidecar rows in sync."""
        with self.lock:
            if self._closing or self.closed or self.error is not None or self._appsrc is None:
                return PushResult.SKIPPED
            if caps_str and caps_str != self._caps_seen:
                self._caps_seen, self._caps_kind = caps_str, parse_caps_kind(caps_str)
                if self._caps_applied not in (None, stream_identity(caps_str)) and not self._format_changed:
                    self._format_changed = True
                    if self.on_format_change is not None:
                        GLib.idle_add(self._report_format_change)
            if self._format_changed:
                self.skipped_awaiting_keyframe += 1
                return PushResult.SKIPPED
            if self._await_key:
                media, sf, nal_len = self._caps_kind or (None, None, 4)
                if not is_sync_point(media, payload, sf, nal_len):
                    self.skipped_awaiting_keyframe += 1
                    return PushResult.SKIPPED
                self._await_key = False
            tail = self.feed_tail
            if tail is not None and len(payload) != self.feed_luma_bytes:
                # The chroma block sits where the plane ends. A frame of any other size would put it
                # somewhere else and record a shifted picture as "lossless": end the session instead.
                self._record_error(f"frame of {len(payload)} bytes on a recorder feed built for "
                                   f"{self.feed_luma_bytes}; refusing to record a misplaced plane")
                return PushResult.DROPPED
            if caps_str and self._caps_applied is None:
                # The NEGOTIATED encoded caps (stream-format + codec_data: the H.264/H.265 parameter
                # sets that hvc1/avc keep in caps, not in the bytes) so appsrc -> parser -> muxer
                # negotiates. The build-time caps were the bare media type.
                self._appsrc.set_property("caps", _caps_from_string(caps_str))
                self._caps_applied = stream_identity(caps_str)
            # A block=true appsrc (a FINITE playback source: pipeline._feed_appsrc_props) is never
            # "full" here -- its push-buffer waits for room instead, which is the whole point of a
            # batch reprocess. Only a block=false feed (a live camera) needs the bound enforced by
            # hand, because appsrc itself never does.
            if not _blocking(self._appsrc):
                max_bytes = self._appsrc.get_property("max-bytes")
                size = len(payload) + (tail.size if tail is not None else 0)
                if max_bytes and self._appsrc.get_property("current-level-bytes") + size > max_bytes:
                    return PushResult.DROPPED   # appsrc block=false never enforces its own bound
            if self.first_pts is None:
                self.first_pts = int(pts)
                self.first_stamp = stamp
                try:
                    self.sidecar.write_header(self._header_factory(stamp, pts, self))
                except OSError as exc:
                    # Metadata writes happen on the camera's feed thread. A recorder I/O
                    # failure must not escape and kill acquisition/preview/transport.
                    self._record_error(f"sidecar header write failed: {exc}")
                    return PushResult.DROPPED
            flow = self._appsrc.emit("push-buffer", _wrap_buffer(payload, pts, stamp.frame_id, tail))
            if flow != Gst.FlowReturn.OK:
                if self._closing and flow == Gst.FlowReturn.EOS:
                    return PushResult.SKIPPED   # close cancelled a blocked replay push, no row
                return PushResult.DROPPED
            self.frames += 1
            self.sidecar.add(stamp, pts)
            return PushResult.OK

    def resync(self) -> None:
        """The source reconnected. A stream-copied recording must resume on a keyframe: the frames before
        it refer to pictures that were lost with the old connection."""
        with self.lock:
            self._await_key = self._encoded

    def begin_close(self) -> None:
        """Stop accepting frames, cancel a blocked push, then join its accounting before draining."""
        with self._close_lock:
            if self.closed:
                return
            self._closing = True
            appsrc = self._appsrc
            # appsrc EOS wakes push-buffer's block=true queue wait without discarding queued
            # buffers. Waiting for self.lock first would deadlock against that push. Keep the
            # live block=false path serialized as before. With no accepted frames the queue
            # cannot be full, so it is safe to join the first push before deciding to send EOS.
            eos_sent = appsrc is not None and self.frames > 0 and _blocking(appsrc)
            if eos_sent:
                appsrc.emit("end-of-stream")
            with self.lock:
                self.closed = True
                # GStreamer 1.20 splitmuxsink can assert on EOS before its first GOP. There is
                # nothing to drain when no frame was accepted (also while waiting for an IDR).
                if appsrc is not None and self.frames and not eos_sent:
                    appsrc.emit("end-of-stream")

    def finish_close(self, timeout_s: float, drops_now: dict) -> dict:
        """Wait (bounded) for the EOS to drain so splitmuxsink finalizes the open segment, set NULL --
        on EVERY path, because NULL is what releases the encoder (an NVENC session is a budgeted
        resource) -- then close the sidecar and attest the session in its JSON. Main-loop thread."""
        if self._bus is not None:
            self._bus.remove_signal_watch()   # the watch must not race timed_pop for the EOS message
        if self._pipeline is not None:
            if self.error is not None:
                self.truncated = True
            elif self.frames == 0:
                pass   # no muxed data, no EOS sent, and no final segment to drain
            elif not self._eos_seen and timeout_s > 0:
                msg = self._bus.timed_pop_filtered(int(timeout_s * Gst.SECOND),
                                                   Gst.MessageType.EOS | Gst.MessageType.ERROR)
                if msg is None:
                    self.truncated = True
                    log.warning("recording session %d: EOS did not drain within %.0fs; the last "
                                "segment may be truncated", self.index, timeout_s)
                elif msg.type == Gst.MessageType.ERROR:
                    err, dbg = msg.parse_error()
                    self.error = f"{err} | {dbg}"
                    self.truncated = True
            elif not self._eos_seen:
                self.truncated = True
        self._teardown_pipeline()
        # Reconcile with the DISK, always -- the bus is only a hint here. The signal watch came off
        # before the drain and the drain is a FILTERED pop (EOS | ERROR), so the final fragment's
        # `splitmuxsink-fragment-closed` -- emitted as the last file closes on EOS -- is discarded
        # unseen. A session that crossed one segment_seconds boundary had 00000 on the list already,
        # so the empty-list fallback never ran and the attestation read `segments: 1` over two files
        # (frames_recorded and the sidecar were right: nothing was lost, one file went uncounted).
        self.segments = sorted(set(self.segments) | set(glob.glob(self.path_base + "-*.mkv")))
        drops = DropStats.delta(drops_now, self.drops_at_start or {})
        attest = {
            "frames_recorded": self.frames,
            "skipped_awaiting_keyframe": self.skipped_awaiting_keyframe,
            "segments": len(self.segments),
            "truncated": self.truncated,
            "error": self.error,
            "first_pts_ns": self.first_pts,
            "session_index": self.index,
        }
        if getattr(self, "settings_path", None):
            attest["settings_file"] = self.settings_path
        # stop() BEFORE write_summary: stop() joins the CSV writer, where the final flush happens, so a
        # failure there sets the writer's failed flag in time for the summary to attest it.
        self.sidecar.stop()
        extra = {"session": attest}
        if getattr(self, "health_summary", None):
            extra["health"] = self.health_summary   # the conditions it was recorded in (docs/HEALTH.md)
        self.sidecar.write_summary(drops, extra)
        return self.describe(final=True)

    def _teardown_pipeline(self) -> None:
        if self._pipeline is not None:
            try:
                self._pipeline.set_state(Gst.State.NULL)
            except Exception as e:   # noqa: BLE001 -- teardown must finish regardless
                log.warning("recording session %d: NULL transition failed: %s", self.index, e)
        self._pipeline = None
        self._appsrc = None
        self._bus = None

    # ---- bus ---------------------------------------------------------------
    def _record_error(self, error: str) -> None:
        if self.error is None:
            self.error = error
            log.error("recording session %d ERROR: %s", self.index, error)
            if self._on_error is not None:
                GLib.idle_add(self._report_error)   # teardown belongs to the main loop

    def _on_bus(self, _bus, msg) -> None:
        t = msg.type
        if t == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            self._record_error(f"{err} | {dbg}")
        elif t == Gst.MessageType.EOS:
            self._eos_seen = True
        elif t == Gst.MessageType.ELEMENT:
            s = msg.get_structure()
            name = s.get_name() if s is not None else None
            if name in ("splitmuxsink-fragment-opened", "splitmuxsink-fragment-closed"):
                loc = s.get_string("location")
                if name == "splitmuxsink-fragment-opened":
                    self._open_fragment = loc or None
                else:
                    if loc:
                        self.segments.append(loc)
                    self._open_fragment = None
                # A file boundary is the one recording event worth telling a viewer about between
                # transitions ("1 file" -> "2 files"); reported outside this dispatch, like an error.
                if self._on_fragment is not None:
                    GLib.idle_add(self._report_fragment)

    def _report_fragment(self) -> bool:
        try:
            self._on_fragment(self)
        except Exception as e:   # noqa: BLE001
            log.warning("recording session %d: fragment hook failed: %s", self.index, e)
        return False   # one-shot

    def _report_format_change(self) -> bool:
        try:
            self.on_format_change(self)
        except Exception as e:   # noqa: BLE001
            log.error("recording session %d: format-change handler failed: %s", self.index, e)
        return False   # one-shot

    def _report_error(self) -> bool:
        try:
            self._on_error(self)
        except Exception as e:   # noqa: BLE001
            log.error("recording session %d: error handler failed: %s", self.index, e)
        return False   # one-shot

    # ---- introspection -----------------------------------------------------
    def describe(self, final: bool = False) -> dict:
        """A fresh dict of scalars (safe to hand to another thread / serialize)."""
        d = {
            "index": self.index,
            "prefix": self.prefix,
            "output_dir": self.output_dir,
            "started_unix_s": self.started_unix_s,
            "frames": self.frames,
            "segments": len(self.segments),
            "open_fragment": self._open_fragment,   # the file being written now; None once finalized
            "skipped_awaiting_keyframe": self.skipped_awaiting_keyframe,
            "error": self.error,
        }
        if getattr(self, "settings_path", None):
            d["settings_file"] = self.settings_path
        if final:
            d.update({
                "truncated": self.truncated,
                "csv": self.sidecar.csv_path,
                "json": self.sidecar.json_path,
                "files": list(self.segments),
            })
        return d
