"""Recorded-run playback source (a GstPipelineSource).

Feeds the service from a run THIS service previously recorded: `<prefix>-NNNNN.mkv`
parts read in order through matroskademux + the sidecar CSV/JSON to re-stamp every
frame with its ORIGINAL FrameStamp
(frame_id, timestamps, provenance) -- so recording, transport, and plugins downstream
behave as if the original camera were live.

A run directory holds one SESSION per lifecycle activate (each its own <prefix> triple);
the replay plays them back to back in timeline order, one reader pipeline per fragment,
with the recorded gaps between them honoured as silence. `replay.run` pins one session.

Two delivery paths, resolved by probing each session's first .mkv part against its sidecar.
The consumer format stays constant; raw recordings can change codec and tiling per session:

  RAW runs (ffv1 / hw-hevc-lossless / x265-lossless, or opt-in lossy x264):
      filesrc ! matroskademux ! decoder ! videoconvert ! <header format> ! rawsink -> on_frame
    Decoded back to the source format (exact pixels only for lossless recordings); a 16-bit
    recording stored as its split 8-bit frame is joined again (gray16_split.join) and a CFA-tiled
    recording is un-tiled per frame (bayer_tile.untile_cfa, the exact inverse) so
    consumers see the original mosaic.

  STREAM-COPY runs (USB-MJPEG / RTSP H.26x, header pixel_format == I420):
      filesrc ! matroskademux ! tee -> decode branch -> rawsink (consumers)
                       -> encsink (on_encoded)      -- the recording stream-copies AGAIN,
    byte-faithful to the original capture, via the base's dual-output machinery.

Timeline (playback: block, docs/PLAYBACK.md): frames are paced against the data's own
stamps from a ZERO -- the run's first frame by default, or `epoch_unix_ns` when an
orchestrator hands every producer of a replay the same one -- so a session recorded ten
minutes into the run comes out ten minutes after release, where a sibling bag player is.
`from_s`/`to_s` window that timeline: release starts at `epoch + from_s`, so skipped time
is not replayed as silence. Pacing/retime/loop semantics are shared with the pcap source
-- see cam_driver.playback.

EOF: the last session's EOS -> `finished` (the main pipeline holds or exits, per
config.hold_on_finish), a flush-seek to 0 (one session) or a rebuild of the first session's
reader when `loop` is on. `restart` from any state -- finished included -- rebuilds that
reader. (Loop + stream-copy note: PTS values repeat each cycle, so the best-effort decode
branch's stamp correlation may briefly cross cycles; the recording branch is in-order.)
"""
from __future__ import annotations

import csv
import logging
import os
import threading
import time
from typing import List, Optional

import gi
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from .. import gray16_split, playback
from ..bayer_tile import normalize_mode, untile_cfa
from ..formats import (FFV1_DECODER, LUMA_COLORIMETRY, encoded_info, parse_pixel_format,
                       select_decoder)
from ..gst_frame import GstFrame
from ..timestamps import FrameStamp, TimestampSource
from ..video_layout import FrameLayout
from .gstbase import GstPipelineSource

log = logging.getLogger(__name__)

# mkv track caps -> the software decode chain for the RAW path. Preserve every stored frame
# and its decoded pixels (lossless recordings must remain bit-exact).
_RAW_DECODE = {
    "video/x-ffv": FFV1_DECODER,   # FFV1: the caps NAME is x-ffv (version rides `ffvversion`)
    "video/x-h265": "h265parse ! avdec_h265",
    "video/x-h264": "h264parse ! avdec_h264",
    "image/jpeg": "jpegdec",
}
# mkv track caps -> formats.encoded_info key for the STREAM-COPY path.
_ENC_KEY = {"image/jpeg": "MJPEG", "video/x-h264": "H264", "video/x-h265": "H265"}


def raw_decode_chain(codec: str, header: dict) -> str:
    """The software decode for a RAW recording, ready for `videoconvert` to its stored format.

    A sidecar carrying recording_colorimetry stored a mono/Bayer plane verbatim in the Y plane of a
    full-range YUV container. capssetter re-asserts that range on the decoded caps so videoconvert
    copies Y back unchanged, whatever range the encoder wrote into the bitstream (NVENC's VUI is not
    relied on). Older sidecars keep the conversion they always had."""
    chain = _RAW_DECODE[codec]
    colorimetry = header.get("recording_colorimetry")
    if colorimetry is None:
        return chain
    if colorimetry != LUMA_COLORIMETRY:
        raise ValueError(f"unsupported recording_colorimetry {colorimetry!r} (expected {LUMA_COLORIMETRY})")
    if Gst.ElementFactory.find("capssetter") is None:
        raise ValueError("capssetter (gst-plugins-good) is required to decode this recording bit-exact")
    return f'{chain} ! capssetter caps="video/x-raw,colorimetry=(string){colorimetry}"'


def legacy_luma_note(header: dict) -> Optional[str]:
    """Why a mono/Bayer recording made before the full-range pin is not bit-exact, or None. Above
    576 rows its plane was squeezed to limited range (with dither) before the lossless codec, so the
    decode is only within a few codes of the sensor (formats.LUMA_COLORIMETRY)."""
    if header.get("recording_colorimetry") or header.get("recording_encoder") not in (
            "hw-hevc-lossless", "x265-lossless"):
        return None
    if parse_pixel_format(header.get("pixel_format") or "GRAY8")[4] or int(header.get("height") or 0) <= 576:
        return None
    return (f"{header['recording_encoder']} recording from before the full-range colorimetry pin: "
            "luma is within a few codes of the sensor, not bit-exact")
# Source shape stays fixed for downstream consumers. Codec and storage tiling belong to each
# session's reader; changing recording settings does not change the sensor's delivered format.
_SHAPE_KEYS = ("pixel_format", "width", "height", "bayer_pattern")


class _WindowIndexUnavailable(ValueError):
    """The compressed stream cannot establish an unambiguous CSV frame boundary."""


class _WindowIndexCorrupt(ValueError):
    """A complete compressed scan disproved the recording's CSV correspondence."""


def _file_signature(path):
    stat = os.stat(path)
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _index_fragment(path, media_pts, first_row, offset, *, max_packets=None):
    """Count demuxed video packets without decoding, verifying every ordinal against CSV PTS.

    A fixed mux offset and Matroska's millisecond rounding are allowed, exactly as in
    export validation. Reordered/B-frame packets, missing PTS, a non-keyframe start,
    or any ambiguity fall back to the ordinary full decode; never guess a row offset.
    This checks compressed packet structure/timing, not skipped pixels' decodability.
    """
    quoted = path.replace('\\', '\\\\').replace('"', '\\"')
    pipeline = Gst.parse_launch(
        f'filesrc location="{quoted}" ! matroskademux ! '
        'appsink name=index sync=false max-buffers=4 drop=false')
    sink, bus = pipeline.get_by_name("index"), pipeline.get_bus()
    count, previous, problem = 0, None, None
    try:
        pipeline.set_state(Gst.State.PLAYING)
        while True:
            sample = sink.emit("try-pull-sample", 5 * Gst.SECOND)
            if sample is None:
                msg = bus.timed_pop_filtered(Gst.SECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
                if msg is None or msg.type != Gst.MessageType.EOS:
                    raise _WindowIndexUnavailable(f"cannot scan fragment {path}")
                if not count:
                    raise _WindowIndexUnavailable(f"empty fragment {path}")
                return count, offset, problem
            buf = sample.get_buffer()
            actual, row = int(buf.pts), first_row + count
            if actual == Gst.CLOCK_TIME_NONE or row >= len(media_pts):
                problem = problem or "missing PTS or more packets than CSV rows"
            if not count and buf.has_flags(Gst.BufferFlags.DELTA_UNIT):
                raise _WindowIndexUnavailable("fragment does not start at a random-access frame")
            if previous is not None and actual < previous:
                # Demux ordinals cannot index presentation-order CSV rows. No amount
                # of scanning the remaining archive can make this layout eligible.
                raise _WindowIndexUnavailable("presentation-reordered packets")
            if buf.has_flags(Gst.BufferFlags.CORRUPTED):
                problem = problem or "corrupt packets"
            if actual != Gst.CLOCK_TIME_NONE and row < len(media_pts):
                if offset is None:
                    offset = actual - media_pts[row]
                if abs(actual - offset - media_pts[row]) > 1_000_000:
                    problem = problem or f"packet {row} does not align with its CSV PTS"
            previous = actual
            count += 1
            if max_packets is not None and count >= max_packets:
                return count, offset, problem
    finally:
        pipeline.set_state(Gst.State.NULL)


def _probe_mkv(path: str, timeout_s: int = 5):
    """The first part's video-track caps name, e.g. 'video/x-ffv', or None."""
    track = _probe_mkv_track(path, timeout_s)
    return track[0] if track else None


def _probe_mkv_track(path: str, timeout_s: int = 5):
    """Read the first part's video track from the matroska headers (PAUSED is enough -- no decode,
    no full-file scan): (caps name, width, height), or None. Width and height are None when the
    headers do not carry them."""
    try:
        pipeline = Gst.parse_launch(f'filesrc location="{path}" ! matroskademux name=d')
    except Exception as e:
        log.warning("replay probe of %s failed to build: %s", path, e)
        return None
    result = {}
    loop = GLib.MainLoop()

    def on_pad(_d, pad):
        caps = pad.get_current_caps()
        s = caps.get_structure(0) if caps and caps.get_size() else None
        if s and (s.get_name().startswith("video/") or s.get_name().startswith("image/")):
            dims = [s.get_int(field) for field in ("width", "height")]
            result["caps"] = (s.get_name(), *(value if ok else None for ok, value in dims))
            loop.quit()

    pipeline.get_by_name("d").connect("pad-added", on_pad)
    bus = pipeline.get_bus()
    bus.add_signal_watch()
    bus.connect("message::error", lambda *_: loop.quit())
    timeout_id = GLib.timeout_add_seconds(timeout_s, loop.quit)
    pipeline.set_state(Gst.State.PAUSED)
    loop.run()
    pipeline.set_state(Gst.State.NULL)
    # tidy the DEFAULT main context: the service's real main loop runs on it later, so a
    # leftover timeout/watch would fire (and hold this closure alive) inside the live run
    src = GLib.MainContext.default().find_source_by_id(timeout_id)
    if src is not None and not src.is_destroyed():
        GLib.source_remove(timeout_id)   # quit came from on_pad/error; the timeout is pending
    bus.remove_signal_watch()
    return result.get("caps")


def _check_glob_hazards(run: playback.RunInfo) -> None:
    """splitmuxsrc matches parts with a simple `*` glob (GPatternSpec: no escapes, no character
    classes) -- refuse the shapes it would silently mis-match rather than deliver a sibling
    run's frames under this run's stamps."""
    playback.check_glob_hazards(run)


class ReplaySource(GstPipelineSource):
    def __init__(self, cfg, pb_cfg=None):   # cfg = config.ReplayConfig, pb_cfg = config.PlaybackConfig
        super().__init__()
        self.cfg = cfg
        self.pb_cfg = pb_cfg
        self._sessions: List[playback.RunInfo] = []
        self._session_stamps: List[playback.FrameStamps] = []   # per session, CSV row N = frame N
        self._session_caps: List[str] = []
        self._csv_signatures = []
        self._window_indexes = {}   # session -> (file signatures, (fragment, first CSV row))
        self._session_idx = 0
        self._first_idx = 0         # the first session inside the window (where a cycle starts)
        self._run: Optional[playback.RunInfo] = None   # the session being read right now
        self._csv_stamps = playback.FrameStamps()
        self._idx = 0
        self._cycle = 0
        self._offset = 0            # retime + loop shift applied to every delivered stamp
        self._buffer_frames = False  # opt-in from CapturePipeline; start() retains its bytes API
        self._shared_memory = False
        # Runtime playback control (docs/PLAYBACK.md). Restart shares the loop wrap's mechanism, so
        # the hook IS _restart, on the main loop. It rebuilds the first reader from any state,
        # `finished` included.
        self._playback = playback.PlaybackState(
            "replay", speed=cfg.speed, loop=cfg.loop, on_restart=self._restart,
            initial_state=getattr(pb_cfg, "initial_state", playback.PLAYING),
            start_at_unix_s=getattr(pb_cfg, "start_at_unix_s", None),
            restartable_when_finished=True)
        self._retime_offset = 0
        self._span_ns = 0           # cycle length: last-first (across sessions) + one median interval
        self._median_ns = playback.DEFAULT_INTERVAL_NS
        self._epoch_ns: Optional[int] = None   # timeline zero, in the DATA's domain (unshifted)
        self._from_ns: Optional[int] = None    # window bounds, unshifted; None = unbounded
        self._to_ns: Optional[int] = None
        self._pacer = self._playback.pacer   # ONE pacer: set_speed reaches the feeder's wait
        self._stop_evt = threading.Event()   # cancels a pacing sleep (recorded gaps can be seconds)
        self._playback._coordination_cancel = self._stop_evt
        self._finished = False
        self._failed = False
        self._window_ended = False  # stream-copy: this reader has passed `to` (see _stamp_probe)
        self._reader_up = threading.Event()   # stream-copy: set_state(PLAYING) has returned (see _stamp_probe)
        self._mkv_caps = None
        self._enc = None            # (caps, parser, decoder) for a stream-copy run
        self._untile = None         # frame-bytes transform back to the source frame: un-tiling a CFA-tiled
        #                             run, or joining a 16-bit run stored as its split 8-bit frame
        self._stored_shape = None   # (gst format, width) the video track holds when that differs (split)
        self._gen = 0               # reader generation: a stale halt/EOS must not touch a new reader
        self._reader_bus = None
        self._epoch_cfg = None      # the CONFIGURED epoch (None = the run's own first frame)
        self._cap_ns = 0            # inter-session silence cap (0 = verbatim; always 0 under an epoch)
        self._discontinuity = False # set at a session boundary, taken by the pipeline's accounting
        self._skipped_ns = 0
        self._user_on_frame = None
        self._user_on_encoded = None

    # ---- lifecycle ---------------------------------------------------------
    def open(self) -> None:
        super().open()
        self._sessions = playback.discover_sessions(self.cfg.path, getattr(self.cfg, "run", ""),
                                                   getattr(self.cfg, "sessions", None))
        self._session_stamps = []
        self._csv_signatures = []
        self._window_indexes.clear()
        for run in self._sessions:
            signature = _file_signature(run.csv_path)
            stamps = playback.load_stamps(run.csv_path)
            if signature != _file_signature(run.csv_path):
                raise ValueError(f"replay: {run.csv_path} changed while loading timestamps")
            if not stamps:
                raise ValueError(f"replay: {run.csv_path} has no frame rows")
            _check_glob_hazards(run)
            self._session_stamps.append(stamps)
            self._csv_signatures.append(signature)
        hdr = self._sessions[0].header
        for run in self._sessions[1:]:
            drift = [k for k in _SHAPE_KEYS if run.header.get(k) != hdr.get(k)]
            if drift:
                raise ValueError(
                    f"replay: sessions differ in shape ({', '.join(drift)}: {self._sessions[0].base} vs "
                    f"{run.base}) -- one run must play as one camera; pin one with replay.run")

        # ---- the timeline: one zero for the whole run (+ the window on it) ----
        self._median_ns = playback.median_interval_ns(self._session_stamps[0].timestamps)
        ts_first = self._session_stamps[0].timestamps[0]
        ts_last = self._session_stamps[-1].timestamps[-1]
        self._span_ns = (ts_last - ts_first) + self._median_ns
        epoch = getattr(self.pb_cfg, "epoch_unix_ns", None)
        self._epoch_cfg = epoch
        from_s = getattr(self.pb_cfg, "from_s", None)
        to_s = getattr(self.pb_cfg, "to_s", None)
        if epoch is not None:
            self._epoch_ns = int(epoch)
            # a shared zero implies the timeline starts there: what came before it is skipped
            self._from_ns = self._epoch_ns + int((from_s or 0.0) * 1e9)
        else:
            self._epoch_ns = ts_first
            self._from_ns = ts_first + int(from_s * 1e9) if from_s is not None else None
        if to_s is not None:
            self._to_ns = self._epoch_ns + int(to_s * 1e9)
        if self._from_ns is not None and self._from_ns > ts_last:
            raise ValueError(f"playback window starts {(self._from_ns - ts_last) / 1e9:.1f}s after the "
                             f"run's last frame -- nothing to play")
        if self._to_ns is not None and self._to_ns <= ts_first:
            raise ValueError("playback window ends before the run's first frame -- nothing to play")
        # the first session with anything inside the window is where every cycle starts
        self._first_idx = 0
        if self._from_ns is not None:
            for i, stamps in enumerate(self._session_stamps):
                if stamps[-1].timestamp_ns >= self._from_ns:
                    self._first_idx = i
                    break
        end_ns = min(ts_last + self._median_ns, self._to_ns) if self._to_ns is not None \
            else ts_last + self._median_ns
        # One cycle's length. On a SHARED timeline (an epoch) it is the true span; with the
        # inter-session silence capped (the bare tool) it is what will actually play, so a
        # viewer's `position / duration` stays honest across a directory of old runs.
        duration_ns = end_ns - self._epoch_ns
        self._cap_ns = int(float(getattr(self.cfg, "gap_max_s", 0) or 0) * 1e9) \
            if self._epoch_cfg is None else 0
        if self._cap_ns > 0:
            for a, b in zip(self._session_stamps, self._session_stamps[1:]):
                gap = b[0].timestamp_ns - a[-1].timestamp_ns
                if gap > self._cap_ns:
                    duration_ns -= gap - self._cap_ns
        self._skipped_ns = 0        # silence skipped so far this cycle (capped gaps)
        self._playback.duration_s = round(duration_ns / 1e9, 3)
        self._playback.epoch_unix_ns = self._epoch_ns
        self._playback.sessions = len(self._sessions)

        if (self.cfg.retime or "original") == "wall":
            self._retime_offset = time.time_ns() - self._epoch_ns   # the zero lands on NOW
        elif self.cfg.retime not in ("", "original"):
            raise ValueError(f"replay.retime: expected 'original' or 'wall', got {self.cfg.retime!r}")
        self._offset = self._retime_offset
        # Release starts at the window's lower bound, while stamps and reported positions
        # retain the original epoch. Anchoring at the epoch would wait out from_s again.
        start_ns = self._from_ns if self._from_ns is not None else self._epoch_ns
        self._pacer.anchor_src_ns = start_ns + self._offset

        # ---- the reader shape, from the first part of each session ----
        caps, tracks = [], []
        for run in self._sessions:
            track = _probe_mkv_track(run.mkv_paths[0])
            if track is None:
                raise ValueError(f"replay: {run.mkv_paths[0]} has no readable video track")
            caps.append(track[0])
            tracks.append(track)
        self._session_caps = caps
        # Stream-copy runs recorded the DELIVERED bitstream; their sidecar header carries the
        # decoded consumer format (I420). New sidecars identify the recorder explicitly: an
        # x264 recording of raw I420 must use the blocking raw reader, preserving every CSV row.
        def copied(header, codec):
            return (codec in _ENC_KEY and header.get("pixel_format") == "I420"
                    and header.get("recording_encoder") in (None, "", "stream-copy"))

        stream_copy = copied(hdr, caps[0])
        if any(copied(run.header, codec) != stream_copy for run, codec in zip(self._sessions, caps)):
            raise ValueError("replay: sessions mix stream-copy and raw recordings; pin one with replay.run")
        if stream_copy:
            # The recording feed exposes one encoded caps/parser contract for its lifetime.
            # Quality/GOP changes in that codec are fine; changing the source codec is not.
            if len(set(caps)) > 1:
                raise ValueError("replay: stream-copy sessions differ in codec; pin one with replay.run")
            self._enc = encoded_info(_ENC_KEY[caps[0]])
        else:
            self._enc = None
            for run, codec, track in zip(self._sessions, caps, tracks):
                if codec not in _RAW_DECODE:
                    raise ValueError(f"replay: unsupported recorded codec {codec!r} in {run.mkv_paths[0]}")
                raw_decode_chain(codec, run.header)        # reject an unknown colorimetry up front
                split = gray16_split.stored_mode(run.header.get("gray16_split_mode")) != "off"
                if split and not (
                        gray16_split.geometry_ok(int(run.header["width"]), int(run.header["height"]))
                        and self._container_format(run.header) in ("GRAY16_LE", "GRAY16_BE")):
                    raise ValueError(f"replay: {run.base} declares a 16-bit split on a frame that cannot "
                                     "have been stored that way")
                # ...and a 16-bit session whose track is not the one its sidecar describes: stored
                # split and read unsplit, or the reverse, there is no frame to hand on.
                gray16_split.check_track(f"replay: {run.mkv_paths[0]}", self._container_format(run.header),
                                         int(run.header["width"]), int(run.header["height"]), split, track)
                note = legacy_luma_note(run.header)
                if note:
                    log.warning("replay: %s: %s", run.base, note)
        self._activate_session(self._first_idx)
        log.info("replay source: %s (%d session(s), %d frames, %s -> %s, ~%.1f fps, %.1fs on the "
                 "timeline%s%s%s%s)",
                 os.path.dirname(self._sessions[0].base), len(self._sessions), sum(map(len, self._session_stamps)),
                 "/".join(dict.fromkeys(caps)), "stream-copy" if stream_copy else hdr.get("pixel_format"),
                 self.delivered_frame_rate or 0.0, self._playback.duration_s,
                 f", epoch {self._epoch_ns}" if epoch is not None else "",
                 f", from {from_s:g}s" if from_s is not None else "",
                 f", to {to_s:g}s" if to_s is not None else "",
                 f", speed x{self.cfg.speed:g}" if self.cfg.speed not in (0.0, 1.0) else "")
        if self.cfg.loop:
            log.info("replay: looping")

    def _activate_session(self, idx: int) -> None:
        self._session_idx = idx
        self._run = self._sessions[idx]
        self._part_idx = 0
        self._mkv_caps = self._session_caps[idx]
        # Reset even when the next session is untiled (e.g. a switch to lossy H.264).
        self._untile = None
        self._stored_shape = None
        hdr = self._run.header
        tile_mode = normalize_mode(hdr.get("cfa_tile_mode", "off"))
        split_mode = gray16_split.stored_mode(hdr.get("gray16_split_mode"))
        if split_mode != "off" and self._enc is None:
            # The track holds high|low bytes side by side in 8 bits; consumers get the 16-bit frame.
            w, h = int(hdr["width"]), int(hdr["height"])
            big = self._container_format(hdr) == "GRAY16_BE"
            self._untile = lambda b: gray16_split.join(b, w, h, big)
            self._stored_shape = ("GRAY8", 2 * w)
            log.info("replay: session %s stores 16-bit frames split (%s) -- joining to the original frame",
                     self._run.base, split_mode)
        elif tile_mode != "off" and self._enc is None:
            w, h = int(hdr["width"]), int(hdr["height"])
            pattern = hdr.get("bayer_pattern") or "rggb"
            layout = FrameLayout("GRAY8", w, h)        # the decoder pads the rows of some widths
            self._untile = lambda b: untile_cfa(layout.pack(b), w, h, mode=tile_mode, pattern=pattern)
            log.info("replay: session %s CFA mode %s/%s -- un-tiling to the original mosaic",
                     self._run.base, tile_mode, pattern)
        self._csv_stamps = self._session_stamps[idx]
        self._part_idx, self._idx = self._window_start(idx)
        self._playback.source_path = self._run.base
        self._playback.proxy = ({**hdr["proxy"], **(getattr(self.cfg, "proxy", None) or {})}
                                if hdr.get("proxy") else None)
        self._playback.session = idx

    def _window_start(self, session_idx):
        """Start at the first fragment intersecting the window, with a verified CSV cursor.

        Late windows only: scanning an archive to avoid a short decoded prefix can
        cost more than it saves, so the first half keeps ordinary sequential replay.
        The first eligible lookup reads the complete compressed session once, checking its
        total count before trusting a fixed mux offset (a missing first packet must
        not masquerade as that offset). Restarts/loops reuse the
        in-memory boundary only while every file's identity/size/timestamps are unchanged.
        Skipped packets are checked against CSV PTS; their pixels are intentionally not
        decoded. Full-file decode validation still requires a replay without a window.
        """
        run, stamps = self._sessions[session_idx], self._session_stamps[session_idx]
        if self._from_ns is None or len(run.mkv_paths) < 2:
            return 0, 0
        target = next((i for i, ts in enumerate(stamps.timestamps) if ts >= self._from_ns), 0)
        if not target or target * 2 < len(stamps):
            return 0, 0
        signature = (_file_signature(run.csv_path), *(_file_signature(p) for p in run.mkv_paths))
        if signature[0] != self._csv_signatures[session_idx]:
            raise ValueError(f"replay: {run.csv_path} changed after loading timestamps; reopen the source")
        cached = self._window_indexes.get(session_idx)
        if cached is not None and cached[0] == signature:
            return cached[1]
        start = (0, 0)
        try:
            media_pts = playback.CompactIntegers()
            with open(run.csv_path, newline="") as stream:
                for row in csv.DictReader(stream):
                    point = int(row["pts_ns"])
                    if point < 0 or (media_pts and point <= media_pts[-1]):
                        raise _WindowIndexUnavailable("CSV PTS is not nonnegative and strictly increasing")
                    media_pts.append(point)
            if len(media_pts) != len(stamps):
                raise _WindowIndexUnavailable("CSV frame count changed")
            first_row, offset, problem = 0, None, None
            for part, path in enumerate(run.mkv_paths):
                count, offset, issue = _index_fragment(path, media_pts, first_row, offset,
                                                       max_packets=target + 1 if part == 0 else None)
                if part == 0 and count > target:
                    # The window lies in fragment zero: no decode can be skipped.
                    # Do not read the rest of an archive merely for a small from_s.
                    start = (0, 0)
                    break
                problem = problem or issue
                if first_row <= target < first_row + count:
                    start = part, first_row
                first_row += count
            else:
                if first_row != len(stamps):
                    raise _WindowIndexCorrupt(f"replay: {run.base} has {first_row} compressed packets but "
                                              f"{len(stamps)} CSV rows; refusing an untrustworthy window")
                if problem:
                    raise _WindowIndexUnavailable(problem)
        except _WindowIndexCorrupt:
            raise
        except (ValueError, KeyError, TypeError, GLib.Error) as exc:
            # Older muxers/recordings can have timing conventions that are unsuitable
            # for indexing. Preserve their existing full-decode behavior and checks.
            log.warning("replay: cannot index window for %s (%s); decoding from the first fragment",
                        run.base, exc)
            start = (0, 0)
        after = (_file_signature(run.csv_path), *(_file_signature(p) for p in run.mkv_paths))
        if after != signature:
            raise ValueError(f"replay: {run.base} changed while indexing the playback window")
        self._window_indexes[session_idx] = signature, start
        if start[1]:
            log.info("replay: window starts at fragment %d; skipping decode of %d CSV-verified packets "
                     "(skipped pixels are not decoded)", start[0], start[1])
        return start

    def configure(self) -> None:
        self._gen += 1
        self._window_ended = False
        super().configure()
        bus = self._pipeline.get_bus()
        bus.add_signal_watch()
        self._reader_bus = bus
        bus.connect("message::eos", self._on_eos, self._gen)
        bus.connect("message::error", self._on_error, self._gen)

    def start(self, on_frame, on_encoded=None, *, buffer_frames=False) -> None:
        self._buffer_frames = buffer_frames
        self._user_on_frame = on_frame
        self._user_on_encoded = on_encoded
        self._start_ns = time.time_ns()
        self._last_data_ns = 0
        self._started = True
        self._play()

    def start_buffers(self, on_frame, on_encoded=None, *, shared_memory=False) -> None:
        """CapturePipeline's optional seam: raw callbacks accept GstFrame as well as bytes.
        Encoded callbacks and CFA un-tiling retain the existing byte path."""
        self._shared_memory = shared_memory
        self.start(on_frame, on_encoded, buffer_frames=True)

    def _propose_allocation(self, sink, query) -> bool:
        """Offer reusable memfd pixels; upstream may decline and use its normal allocator.

        No video-meta/alignment option: our consumers use the standard caps layout, not
        decoder-specific padded strides. Never impose a finite pool limit: recording and
        late/paused consumers can retain buffers while the decoder needs another frame.
        """
        try:
            gi.require_version("GstAllocators", "1.0")
            gi.require_version("GstVideo", "1.0")
            from gi.repository import GstAllocators, GstVideo
            GstAllocators.ShmAllocator.init_once()
            caps, _ = query.parse_allocation()
            if caps is None or not caps.is_fixed():
                return False
            info = GstVideo.VideoInfo.new_from_caps(caps)
            allocator = GstAllocators.ShmAllocator.get()
            if allocator is None or info.size <= 0:
                return False
            pool = GstVideo.VideoBufferPool.new()
            config = pool.get_config()
            Gst.BufferPool.config_set_params(config, caps, info.size, 2, 0)
            Gst.BufferPool.config_set_allocator(config, allocator, None)
            if not pool.set_config(config):
                return False
            query.add_allocation_pool(pool, info.size, 2, 0)
            query.add_allocation_param(allocator, None)
            return True
        except (AttributeError, ImportError, TypeError, ValueError, RuntimeError) as exc:
            log.warning("replay: shared allocation unavailable, using transport copy: %s", exc)
            return False

    def _on_raw(self, sink) -> Gst.FlowReturn:
        if not self._buffer_frames or self._untile is not None:
            return super()._on_raw(sink)
        sample = sink.emit("pull-sample")
        if sample is None:
            return Gst.FlowReturn.OK
        self._note_caps(sample)
        buf = sample.get_buffer()
        # Use the same stamp/pacing point as GstPipelineSource._on_raw. The wrapped callback
        # still enforces the playback window; skipped frames never become Python image bytes.
        stamp = self._stamp_for(buf) if self.encoded_caps is not None else self._new_stamp(buf)
        self._raw_delivered += 1
        if self._on_frame is not None:
            self._on_frame(stamp, GstFrame(buf))
        return Gst.FlowReturn.OK

    def _wrapped_callbacks(self):
        """The consumer callbacks with the window filter (frames outside `from`/`to` are decoded
        but never delivered) and, for a CFA-tiled run, the un-tiling in front."""
        inner_frame, inner_enc, untile = self._user_on_frame, self._user_on_encoded, self._untile

        def on_frame(st, data):
            if self._playback.coordinated and not self._coordinated_frame(st, decoded=True):
                return
            if inner_frame is not None and self._deliverable(st):
                inner_frame(st, untile(data) if untile is not None else data)

        def on_encoded(st, data, caps=None):
            if self._playback.coordinated and not self._coordinated_frame(st, decoded=False):
                return
            if inner_enc is not None and self._deliverable(st):
                inner_enc(st, data, caps)

        return on_frame, (on_encoded if inner_enc is not None else None)

    def _coordinated_frame(self, st, *, decoded):
        # Decode into the appsink before declaring readiness. Both raw and encoded
        # callbacks retain their first frame here; neither transport nor recording sees
        # it until the common release. Nonleaky queues preserve the preroll tail too.
        if not self._deliverable(st):
            if (decoded and self._to_ns is not None
                    and st.timestamp_ns - self._offset >= self._to_ns and not self._finished):
                self._finish(self._gen)
            return False
        if decoded:
            self._playback.prepared()
        if self._playback.wait_if_paused(cancel=self._stop_evt) == playback.STOP:
            return False
        self._pacer.wait(st.timestamp_ns, cancel=self._stop_evt)
        if self._playback.wait_if_paused(cancel=self._stop_evt) == playback.STOP:
            return False
        if decoded:
            self._playback.note_frame(st.timestamp_ns,
                                     cycle_base_ns=self._epoch_ns + self._offset + self._skipped_ns)
        return self._deliverable(st)

    def _play(self) -> None:
        """Arm the CURRENT reader pipeline: connect its sinks and set it PLAYING."""
        self._on_frame, self._on_encoded = self._wrapped_callbacks()
        self._stamps.clear()   # the base's PTS-keyed correlation memo is per reader pipeline
        self._rawsink.connect("new-sample", self._on_raw)
        # Arm each newly built reader, including session changes/restarts. Restrict this to
        # raw recordings; encoded/HW decode and CFA transforms retain their existing allocators.
        if (self._buffer_frames and self._shared_memory and not self._enc
                and self._untile is None):
            from gi.repository import GObject
            if GObject.signal_lookup("propose-allocation", self._rawsink.__gtype__):
                self._rawsink.connect("propose-allocation", self._propose_allocation)
        if self._encsink is not None:
            self._encsink.connect("new-sample", self._on_enc)
        self._reader_up.clear()
        try:
            self._pipeline.set_state(Gst.State.PLAYING)
        finally:
            self._reader_up.set()

    def _rebuild(self, idx: int) -> None:
        """Tear the current reader down and bring up session `idx`'s (main loop)."""
        self._halt_reader()
        self._activate_session(idx)
        self._discontinuity = True   # the next frame id continues from another session's counter
        self.configure()
        self._play()

    def take_discontinuity(self) -> bool:
        r, self._discontinuity = self._discontinuity, False
        return r

    def _halt_reader(self) -> None:
        if self._pipeline is None:
            return
        self._gen += 1                    # anything the old reader still posts is stale
        self._stop_evt.set()              # wake a pacing sleep so NULL isn't blocked by it
        self._remove_reader_watch()
        self._pipeline.set_state(Gst.State.NULL)
        self._stop_evt.clear()

    def _remove_reader_watch(self) -> None:
        bus, self._reader_bus = self._reader_bus, None
        if bus is not None:
            bus.remove_signal_watch()

    # ---- mini-pipeline -----------------------------------------------------
    def _pipeline_desc(self) -> str:
        hdr = self._run.header
        w, h = int(hdr["width"]), int(hdr["height"])
        # splitmuxsrc's prepare/seek race can emit the first encoded buffer twice
        # (reproduced on 1.28.8), shifting every subsequent CSV row. Each splitmuxsink
        # fragment is independently decodable. Read exact paths one at a time and
        # retain the session's CSV cursor across fragment boundaries instead.
        path = self._run.mkv_paths[self._part_idx].replace('\\', '\\\\').replace('"', '\\"')
        src = f'filesrc location="{path}" ! matroskademux'
        raw_sink = "appsink name=rawsink emit-signals=true max-buffers=8 drop=false sync=false"
        if self._enc:
            _caps, parser, sw_decoder = self._enc
            decoder, conv = select_decoder(sw_decoder, self._hw_decode_available(),
                                           getattr(self.cfg, "decoder", "auto"))
            # async=false: by default no sink starts until EVERY sink has a buffer. The encoded one had its
            # first AU at once and sat on it, its queue filled, the tee stopped -- while the decoder still
            # needed a dozen AUs (one per frame thread) for its first picture. Nothing ever moved again.
            #
            # Neither branch drops. This is a file: a slow decoder or consumer costs time, not frames, and
            # one AU missing breaks every picture up to the next keyframe, which the decoder hands on as good.
            #
            # Both queues are bounded in frames alone, not by the default second. A coordinated start holds
            # the first AU until a picture is decoded, and one second of a 5 fps camera is too few AUs for
            # that. 40 > 16 frame threads (gst-libav's limit) + 16 reordered pictures (the codecs').
            queue = "queue max-size-time=0 max-size-bytes=0 max-size-buffers"
            # The file holds whole JPEGs. jpegparse would only re-time them (on 1.20 in the buffer both
            # branches share), and _stamp_for, which goes by PTS, would give them other frames' stamps.
            parser = "" if parser == "jpegparse" else f"{parser} ! "
            return (
                f"{src} ! tee name=st "
                f"st. ! {queue}=8 ! {parser}{decoder} ! {conv} ! "
                f"video/x-raw,format=I420,width={w},height={h} ! {raw_sink} async=false "
                f"st. ! {queue}=40 ! appsink name=encsink emit-signals=true max-buffers=8 drop=false "
                f"sync=false async=false"
            )
        gst_format = self._container_format(hdr)
        if self._stored_shape is not None:
            gst_format, w = self._stored_shape       # what the track holds; _untile restores the frame
        return (f"{src} ! {raw_decode_chain(self._mkv_caps, hdr)} ! videoconvert n-threads=2 ! "
                f"video/x-raw,format={gst_format},width={w},height={h} ! {raw_sink}")

    @staticmethod
    def _container_format(hdr: dict) -> str:
        """The GStreamer raw format the recording actually rode in. Aravis-style names
        (Mono8/BayerRG8/Mono16) ride GRAY8/GRAY16_LE containers; GStreamer-native ones
        (GRAY8/GRAY16_LE/I420/...) are literal. This mirrors formats.parse_pixel_format
        without re-deriving bayer/bit metadata the header already carries."""
        pf = hdr.get("pixel_format") or "GRAY8"
        from ..formats import parse_pixel_format
        return parse_pixel_format(pf)[0]

    # ---- the window --------------------------------------------------------
    def _deliverable(self, st: FrameStamp) -> bool:
        if self._failed or self._stop_evt.is_set():
            return False
        raw = st.timestamp_ns - self._offset
        if self._from_ns is not None and raw < self._from_ns:
            return False
        if self._to_ns is not None and raw >= self._to_ns:
            return False
        return True

    def _stamp_probe(self, pad, info) -> Gst.PadProbeReturn:
        """A stream-copy run ends its window HERE: the first AU at or past `to` is replaced by EOS behind
        the AUs still queued in both branches (and in the decoder), and _on_eos finishes once they are
        out. Finishing at the tee cut them off. The AU itself meets a closed pad, which stops the reader."""
        # No AU passes before set_state(PLAYING) has returned. An async=false sink that gets one earlier can go
        # PLAYING by itself, and then holds its lock for as long as our callback takes. set_state needs that
        # lock: in a coordinated start the callback waits for the release, and the release for this thread.
        self._reader_up.wait()
        # Pictures find their stamp by PTS, and the file has those in whole milliseconds: AUs that came in one
        # burst (a camera's first GOP) can share one. The parser drops a repeated PTS and the decoder makes one
        # up, which no stamp has. Nobody else holds the buffer yet, so tell them apart by a nanosecond here.
        buf = info.get_buffer()
        pts = buf.pts
        while pts in self._stamps:
            pts += 1
        if pts != buf.pts:
            buf.pts = pts
        ret = super()._stamp_probe(pad, info)
        if self._window_ended:
            for branch in pad.get_parent_element().srcpads:
                branch.push_event(Gst.Event.new_eos())
        return ret

    # ---- re-stamping (frame N of the recording = CSV row N) ----------------
    def _new_stamp(self, buf) -> FrameStamp:
        self._last_data_ns = time.time_ns()
        idx = self._idx
        self._idx += 1
        if idx < len(self._csv_stamps):
            st = playback.shift_stamp(self._csv_stamps[idx], self._offset)
        else:
            # A crash can cut the CSV short. Never invent provenance for unindexed video.
            if not self._failed:
                log.error("replay: recording has more frames than %s has rows -- "
                          "ending incomplete replay at row %d", self._run.csv_path, idx)
                self._failed = True
                self._finish(self._gen)
            # The callback contract still requires a stamp, but _deliverable suppresses it.
            return playback.shift_stamp(self._csv_stamps[-1], self._offset)
        raw = st.timestamp_ns - self._offset
        if self._from_ns is not None and raw < self._from_ns:
            return st                      # before the window: decoded, never paced or delivered
        if self._to_ns is not None and raw >= self._to_ns:
            if self._enc:
                self._window_ended = True   # _stamp_probe ends the stream
            elif not self._finished and not self._playback.coordinated:
                log.info("replay: window end reached (%d frames delivered)", idx)
                self._finish(self._gen)
            return st
        if self._playback.coordinated:
            return st  # the decoded/output callbacks own coordinated readiness and pacing
        # blocks the streaming thread = natural backpressure; stop() cancels the sleep
        # (a recorded gap can be seconds long and must not stall shutdown). A pause holds HERE
        # too -- the decode pipeline simply waits on its own thread, exactly like a long gap.
        # A boot hold lets the FIRST frame through (consumers negotiate + show it), then holds.
        if self._playback.take_preroll():
            return st                      # a preview of the held frame, not playback progress
        if self._playback.wait_if_paused(cancel=self._stop_evt) == playback.STOP:
            return st
        self._pacer.wait(st.timestamp_ns, cancel=self._stop_evt)
        # a pause that landed during the sleep holds this frame too (position stays put)
        if self._playback.wait_if_paused(cancel=self._stop_evt) == playback.STOP:
            return st
        self._playback.note_frame(st.timestamp_ns,
                                  cycle_base_ns=self._epoch_ns + self._offset + self._skipped_ns)
        return st

    def stop(self) -> None:
        self._gen += 1        # invalidate pending EOS/quiesce callbacks before releasing the reader
        self._stop_evt.set()   # wake a pacing sleep so set_state(NULL) isn't blocked by it
        self._playback.cancel_start_gate()
        self._playback.stop_coordination()
        self._remove_reader_watch()
        super().stop()

    # ---- EOF / sessions / loop ---------------------------------------------
    def _check_row_count(self) -> bool:
        """Frame N of the recording is re-stamped from CSV row N (ordinal, not keyed), which holds
        only while every row has a corresponding frame. A window's skipped prefix is counted
        by the verified compressed index; the remaining frames are counted by the reader.
        Fewer frames than rows means a frame went missing -- and every row after it was
        attached to the wrong frame. Say so, loudly, rather than let a silently mis-stamped
        reprocess look complete. (More frames than rows is handled in _new_stamp.)"""
        rows = len(self._csv_stamps)
        if self._idx != rows:
            log.error("replay: %s has %d rows but %d frames were accounted for -- rows after the "
                        "first missing frame were attached to the wrong frames; the re-recorded "
                        "stamps are NOT trustworthy for this run", self._run.csv_path, rows, self._idx)
            return False
        return True

    def _finish(self, gen: int) -> None:
        """End of data (streaming thread or main loop): mark finished and, from the main loop,
        quiesce the reader so a `to`-window end doesn't keep decoding the tail for nothing. A reader
        being torn down ends nothing: the join wakes a held one, and its next frame can be past `to`."""
        if self._stop_evt.is_set():
            return
        self._finished = True
        self._playback.mark_finished("replay failed" if self._failed else None)
        GLib.idle_add(self._quiesce, gen)

    def _quiesce(self, gen: int) -> bool:
        if (gen == self._gen and self._pipeline is not None and self._finished
                and not self._stop_evt.is_set()):
            self._pipeline.set_state(Gst.State.PAUSED)   # NULL would drop the reader a restart reuses
        return False

    def _on_eos(self, _bus, _msg, gen: int) -> None:
        if gen != self._gen or self._finished:
            return   # a reader already replaced (restart raced the EOS)
        if self._window_ended:
            log.info("replay: window end reached at row %d", self._idx - 1)
            self._finish(gen)
            return
        if self._part_idx + 1 < len(self._run.mkv_paths):
            self._halt_reader()
            self._part_idx += 1
            # Keep _idx, the pacer and the session binding: a fragment is not a new
            # recording session. EOS has already drained both output branches.
            self.configure()
            self._play()
            return
        if not self._check_row_count():
            self._failed = True
            self._finish(gen)
            return
        nxt = self._session_idx + 1
        if nxt < len(self._sessions) and (self._to_ns is None or
                                          self._session_stamps[nxt][0].timestamp_ns < self._to_ns):
            gap_ns = self._session_stamps[nxt][0].timestamp_ns - self._csv_stamps[-1].timestamp_ns
            cap_ns = self._cap_ns
            capped = 0 < cap_ns < gap_ns
            log.info("replay: session %d/%d done -> session %d (%s, %.1fs after it on the timeline%s)",
                     self._session_idx + 1, len(self._sessions), nxt + 1,
                     os.path.basename(self._sessions[nxt].base), gap_ns / 1e9,
                     f"; waiting {cap_ns / 1e9:.0f}s, not the recorded gap" if capped else "")
            if capped:
                # stamps stay verbatim (provenance); only the WAIT shrinks: re-anchor the pacer so
                # the next session's first frame is due cap_ns of data-time from now
                first = self._session_stamps[nxt][0].timestamp_ns + self._offset
                self._pacer.reset(first - cap_ns)
                self._skipped_ns += gap_ns - cap_ns   # position keeps counting effective time
            self._rebuild(nxt)
            return
        if not self._playback.loop:
            log.info("replay: end of run (%d session(s))", len(self._sessions))
            self._finish(self._gen)
            return
        self._restart(reason="loop")

    def _restart(self, reason: str = "restart") -> None:
        """Back to the start of the run: the next cycle's stamps are shifted past this one's, the
        pacer re-anchors at now, and the reader either flush-seeks to 0 (a loop wrap in one session)
        or is rebuilt on the first session. The loop wrap, an operator's `restart`, and a restart
        from `finished` are one mechanism (main-loop thread: the bus handler's, and the zenoh
        adapter dispatches there). Raises on a failed rebuild so a request is a legible refusal."""
        single = self._part_idx == 0 and (len(self._sessions) == 1 or self._session_idx == self._first_idx)
        # Only a loop wrap may keep the reader: EOS has drained it. Mid-play a frame can be in
        # flight and no reset is safe around a flush-seek: before it, that frame takes row 0 and
        # shifts the whole cycle a row; after it, the new pass may already be stamping.
        seek = reason == "loop" and single and self._pipeline is not None
        if not seek:
            # A reader on its way out still drains the frames past `to` on its own thread. Join it
            # before opening the new cycle: a tail frame that found `_finished` clear would end it
            # (the watchdog then exits a bare run), and what it posted until now is reset below.
            self._halt_reader()
        self._cycle += 1
        self._offset = self._retime_offset + self._cycle * self._span_ns
        self._playback.mark_cycle(self._cycle)
        self._skipped_ns = 0
        self._playback.take_restart()   # the feeder needs no flag: the seek/rebuild does the work
        start_ns = self._from_ns if self._from_ns is not None else self._epoch_ns
        self._pacer.reset(start_ns + self._offset)
        self._finished = False
        self._failed = False
        log.info("replay: %s -> cycle %d (timestamps shifted %+.3fs)",
                 reason, self._cycle, self._cycle * self._span_ns / 1e9)
        if seek:
            self._idx = 0
            if self._pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH, 0):
                return
            log.error("replay: %s seek failed (parts moved/deleted?) -- rebuilding the reader", reason)
        try:
            self._rebuild(self._first_idx)
        except Exception as e:   # noqa: BLE001 -- surfaced as a refusal / the end of playback
            log.error("replay: %s could not rebuild the reader: %s -- ending playback", reason, e)
            if reason != "loop":
                raise RuntimeError(f"reader rebuild failed: {e}") from e
            self._failed = True
            self._finished = True

    def _on_error(self, _bus, msg, gen: int) -> None:
        if gen != self._gen:
            return
        err, dbg = msg.parse_error()
        log.error("replay pipeline error: %s | %s -- ending playback", err, dbg)
        self._failed = True     # surfaces as a non-zero exit; recording finalizes regardless
        self._finished = True
        self._playback.mark_finished(str(err))

    @property
    def playback(self):
        return self._playback

    def provenance(self) -> dict:
        result = {"replay_of": [r.base for r in self._sessions], "replay_epoch_unix_ns": self._epoch_ns}
        proxies = [r.header["proxy"] for r in self._sessions if r.header.get("proxy")]
        if proxies:
            result["replay_proxies"] = [{**p, **(getattr(self.cfg, "proxy", None) or {})} for p in proxies]
        return result

    @property
    def finite(self) -> bool:
        # Always: loop mode never EOFs, but a mini-pipeline ERROR must still end the run
        # (finished is set there too) instead of idling forever.
        return True

    @property
    def finished(self) -> bool:
        return self._finished or self._playback.coordination_error is not None

    @property
    def finished_error(self) -> bool:
        return self._failed or self._playback.coordination_error is not None

    @property
    def delivered_frame_rate(self):
        if self.cfg.frame_rate:
            return float(self.cfg.frame_rate)
        return 1e9 / self._median_ns if self._median_ns else None

    # ---- introspection -----------------------------------------------------
    def geometry(self):
        hdr = self._sessions[0].header
        return (0, 0, int(hdr["width"]), int(hdr["height"]))

    def pixel_format(self) -> str:
        return "I420" if self._enc else (self._sessions[0].header.get("pixel_format") or "GRAY8")

    @property
    def encoded_caps(self):
        return self._enc[0] if self._enc else None

    @property
    def encoded_parser(self):
        return self._enc[1] if self._enc else None

    @property
    def tick_frequency_hz(self) -> int:
        return int(self._sessions[0].header.get("tick_frequency_hz") or 0)

    @property
    def ptp_locked(self) -> bool:
        return bool(self._sessions[0].header.get("ptp_synced"))

    @property
    def active_timestamp_source(self) -> str:
        return self._sessions[0].header.get("timestamp_source") or TimestampSource.SYSTEM.value
