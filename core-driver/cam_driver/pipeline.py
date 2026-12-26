"""GStreamer pipeline: source-fed appsrc -> tee -> [raw endpoint][preview], a separate transport
appsrc carrying frames to out-of-process plugins, and -- while a recording SESSION is open -- a
per-session recorder pipeline fed by its own appsrc (session.py; opened and finalized by the
lifecycle transitions activate / deactivate, see lifecycle.py).

The capture source (see cam_driver.sources) delivers (FrameStamp, image_bytes) per frame
to on_frame(), which is source-agnostic and:
  - sets the GstBuffer PTS = (timestamp - base) and OFFSET = frame_id,
  - pushes the raw video into the main appsrc (optional raw shm / preview),
  - feeds the open recording session, if any (CFA-tiled when configured),
  - and -- rate-limited -- pushes a copy into the transport appsrc for plugins.

Live and replay sources can deliver a GstFrame instead of bytes: downstream buffers share its
pixel memory, and transport decimation precedes materialization. Live sources first detach from
their capture pool; Python pixel transforms retain the byte path.

The plugin transport endpoint has two implementations, picked at build() by capability:
  - JP7 (GStreamer >= 1.24, `unixfdsink` present): a `unixfdsink` carrying NATIVE caps
    (video/x-raw GRAY8/16 for mono, video/x-bayer,<pattern> for Bayer) + buffer fields
    over SCM_RIGHTS. Byte payloads and older runtimes use a memfd copy. On 1.28+, GstFrame shares
    FD-backed pixels or lets unixfdsink copy into its native pool. No header -- the stream
    is self-describing. frame_id rides in buffer.offset, the absolute capture ns
    in buffer.offset_end (an absolute-ns PTS stalls downstream flow); PTS stays relative.
  - JP6 (GStreamer 1.20, no unixfd): a `shmsink` carrying a custom 36-byte
    `application/x-cam-frame` header (shm drops caps/PTS/meta, so we prepend our own).

unixfd REPLACES the header endpoint where available (not both); the raw headless shm sink
(raw_endpoint) is independent and config-gated on both platforms.

Why a separate transport appsrc rather than a post-tee transform: the transport branch needs
its own caps/allocation (header bytes on shm, memfd buffers on unixfd) that the tee can't
negotiate across branches. Building it in the feeder -- which already holds the absolute
timestamp + frame_id -- avoids a fragile post-tee buffer rewrite, and rate limiting becomes
a simple time check here.

NOTE (packed formats): assumes 8-bit or 16-bit-aligned data (Mono8 / Mono16 / Bayer*8).
Packed formats (Mono10p/Mono12Packed) need a bit-unpack step not implemented yet.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
import logging
import uuid
import math
import os
import threading
import time
from collections import OrderedDict
from fractions import Fraction
from types import SimpleNamespace
from typing import Optional

import gi
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from . import gray16_split
from . import recorder as rec
from . import transport
from . import bounded
from . import recording_settings as settings
from .config import unique_run_prefix
from .consumers import TransportConsumers
from .dropstats import DropStats
from .formats import bytes_per_frame, parse_pixel_format
from .gst_frame import FramePayload, GstFrame
from .lifecycle import ACTIVATING, ACTIVE, DEACTIVATING, INACTIVE
from .session import SESSION_CLOSE_S, SESSION_DRAIN_S, PushResult, RecordingSession, SessionClose
from .sidecar import SidecarHeader
from .sources.base import SourceConfigChanged
from .timestamps import FrameStamp
from .video_layout import FrameLayout, colorimetry_numbers

log = logging.getLogger(__name__)

# appsrc queue bounds, in FRAMES (x frame size -> max-bytes). appsrc with block=false does NOT
# enforce its own bound -- past max-bytes it keeps queueing and push-buffer still returns OK -- so
# the feeder checks the fill level before each push (_queue_full) and drops WITH accounting,
# instead of growing RAM at sensor bandwidth until the OOM killer takes the recording with it.
_REC_QUEUE_FRAMES = 32   # the recording session's appsrc (+ camsrc): ride out brief stalls before dropping
_PUB_QUEUE_FRAMES = 8    # best-effort publish feeds (transport/unixfd): drop early, stay lean

# A forward PTS step larger than this is a CLOCK-SOURCE change, not a capture gap -- e.g. an RTSP
# reopen drops the NTP anchor, so frames carry host arrival time until the first RTCP SR and then
# jump to the camera's wall-clock (the two clocks are minutes-to-hours apart). Left alone, that step
# lands in the muxer: splitmuxsink's max-size-time is exceeded by every subsequent buffer, so it cuts
# a file per keyframe until the disk fills. Absorbed, the recording timeline stays continuous and the
# TRUE per-frame timestamp is still in the sidecar CSV, so absolute time is recoverable either way.
# A genuine outage shorter than this (a reconnect) stays visible as a real gap in the recording.
# Deliberate trade-off: a real outage LONGER than this (a camera reboot is 1-2 min) is collapsed to one
# frame interval in the recording too -- the sidecar CSV keeps the true stamps. The stamp's provenance
# (FrameStamp.source flips SYSTEM -> RTP_NTP once the RTCP anchor returns) is NOT a cleaner signal: a
# source flip also brackets a REAL gap (the reconnect test's 18.4 s stall straddles one), so keying
# the rebase on it would collapse exactly the gaps this threshold exists to preserve. Revisit if a
# deployment must record across minute-long outages with an honest timeline.
_MAX_PTS_JUMP_NS = 60 * 1_000_000_000
# How far the plugin transport's timeline may fall behind the pipeline clock (_transport_pts).
_MAX_TRANSPORT_LAG_NS = 1_000_000_000

# Per-frame PTS memo depth. Only needs to span the lag between the two callbacks of a stream-copy
# source (decode branch vs encoded branch); 256 frames is seconds of slack at any real frame rate.
_PTS_MEMO_FRAMES = 256

# How long shutdown waits for an in-flight reconnect before giving up on a deterministic device
# release. Sits inside the supervisor's CORE_STOP_GRACE_S, which sits inside compose's
# stop_grace_period -- keep all three in step. This is deliberately SHORTER than a full reopen
# (open + configure + up to ptp_lock_timeout_s of PTP wait, 10s by default): that only works
# because the PTP wait polls the stop event (source.stop_event -> camera.enable_ptp), so once
# shutdown() sets it the residual is a handful of Aravis control round-trips. If a join timeout
# warning shows up here, make the offending wait interruptible -- do NOT raise this constant, or
# the whole stop chain stops fitting inside CORE_STOP_GRACE_S and the supervisor's kill() lands
# mid-finalization again (truncated .mkv, unreleased control privilege).
_RECONNECT_JOIN_S = 5.0

# How long shutdown waits for the main pipeline to reach NULL (milliseconds, unless a sink is stuck).
# The device is released after it, and must be released whatever a sink does.
_PIPELINE_NULL_S = 2.0
# ... and for the source to stop and to close when its feed thread is known to hang in the recorder.
_STUCK_SOURCE_S = 2.0
# The whole stop, as the supervisor's CORE_STOP_GRACE_S allows it with something to spare. What is left
# of it once the device is released goes to a recording whose disk may still come back (main.py).
STOP_BUDGET_S = 18.0

# Health-tick period. Also the window the stall check reasons over: no frames for this long, with no
# reconnect in progress, is a stall rather than an idle.
_HEALTH_INTERVAL_S = 30
PROGRESS_INTERVAL_S = 5   # descriptor republish cadence while a recording session is open


def _new_buffer(payload: FramePayload, pts: int, frame_id: int):
    if isinstance(payload, GstFrame):
        return payload.to_buffer(pts, frame_id)
    buf = Gst.Buffer.new_wrapped(payload)
    buf.pts = pts
    buf.dts = Gst.CLOCK_TIME_NONE
    buf.offset = frame_id
    return buf


class CapturePipeline:
    def __init__(self, cfg, source):
        self.cfg = cfg
        self.source = source
        self.drops = DropStats()
        self.pipeline: Optional[Gst.Pipeline] = None
        self.appsrc: Optional[Gst.Element] = None
        self.transport_src: Optional[Gst.Element] = None
        self.unixfd_src: Optional[Gst.Element] = None
        self.loop: Optional[GLib.MainLoop] = None
        self._base_ts: Optional[int] = None
        self._last_pub_ts: Optional[int] = None
        self._pub_seq = 0                           # frames seen by the every-Nth decimator (_should_publish)
        self._pub_err_last: float = 0.0             # monotonic s of the last logged publish error
        self._last_pts: Optional[int] = None        # for the monotonic-PTS guard
        self._pts_skew = 0                          # accumulated discontinuity correction (see _pts_for)
        self._pts_warn_last: float = 0.0            # monotonic s of the last logged PTS rebase
        self._pts_memo: "OrderedDict[tuple, int]" = OrderedDict()   # (frame_id, timestamp_ns) -> pts (bounded)
        self._frame_interval_ns = 1_000_000         # set in build() from frame_rate
        self._reconnecting = False
        self._last_health_frames = 0   # frames at the previous health tick (stall detection)
        self._reconnect_thread: Optional[threading.Thread] = None   # owned so shutdown can join it
        self._stop_event = threading.Event()         # wakes the reconnect backoff on shutdown
        # Parked on the source so the long waits INSIDE reopen() (the GigE PTP lock poll) see the
        # stop too -- the join budget below is shorter than those waits by design.
        source.stop_event = self._stop_event
        self._n_pushed = 0
        self._gst_format = "GRAY8"
        self._bits = 8
        self._bayer = None
        self._is_color = False
        self._width = 0
        self._height = 0
        self._image_size = 0
        self._stopping = False
        self._fatal = False                # pipeline ERROR / fatal source change -> non-zero exit
        self._have_unixfd = False          # JP7 (GStreamer 1.24): unixfd transport available
        self._unixfd_path = None
        self._fd_alloc = None              # GstAllocators.FdAllocator -> memfd buffers for unixfd
        self._consumers: Optional[TransportConsumers] = None   # who reads the plugin endpoint
        self.stop_began = 0.0              # time.monotonic() when the stop started
        self._source_stuck = False         # its feed thread hangs in the recorder: never wait for it
        self._closing: Optional[SessionClose] = None   # a close that was given up on; may still finish
        self._unixfd_pool = False          # GStreamer 1.28 can pool/copy ordinary GstFrame buffers
        self._GstAllocators = None
        self._tile_mode = "off"            # off | plain | green_diff | rct (recording.bayer_tile)
        self._tiler = None                 # closure: frame_bytes -> tiled bytes (lazy; needs numpy)
        self._stream_copy = False          # encoded source -> recorder muxes the delivered bitstream verbatim
        self._discard_main = False         # neither local preview nor raw endpoint: nothing reads camsrc
        # A finite (playback) source at its end: exit 0 (the bare tool) or HOLD -- finalize the open
        # session, keep serving consumers + the control plane, accept `restart` (docs/PLAYBACK.md).
        # main sets it from config.hold_on_finish; the hook tells the lifecycle a session closed.
        self.hold_on_finish = False
        self.on_playback_finished = None
        self._held = False
        self._still = None                 # the last frame handed to the transport (see _publish_transport)
        self._still_pushed_mono = 0.0
        # The transport's OWN timeline (see _transport_pts): wall-paced for playback; live capture
        # keeps source timing. A held preview never repeats a timestamp or steps backward.
        self._tpts_shift_ns = 0
        self._tpts_last = None
        self._tpts_last_mono = 0.0
        self._tpts_lock = threading.Lock()
        self._base_lock = threading.Lock()  # base-ts init is shared by the raw + encoded callbacks
        # Recording SESSIONS (session.py / lifecycle.py): the recorder is a per-session pipeline fed by
        # its own appsrc, opened by activate() and finalized by deactivate(). _session is read ONCE per
        # frame on the source threads, and is published as None BEFORE a session starts closing.
        self._session: Optional[RecordingSession] = None
        self._session_seq = 0
        self._lifecycle = INACTIVE
        self._last_result: Optional[dict] = None
        self._session_factory = RecordingSession   # swapped for a stub by the unit tests
        self._recorder_desc = rec.build_recorder_description   # ditto (it probes the element registry)
        self._stalled = False                       # the health tick saw no frames in its last window
        self._fps = 0.0
        self._raw_caps = ""
        self._framerate = "0/1"         # the framerate field of _raw_caps, for the caps the recorder is fed
        self._enc_parser = None
        self._rec_enc = None                        # the recorder's resolved encoder (build-time probe)
        # How a mono/Bayer plane is fed to the hardware lossless encoder (recorder.LUMA_FEEDS): "nv12" /
        # "videoconvert", or None when the recorder is anything else. With "nv12" the recorder appsrc has
        # its own caps and every frame gets _rec_chroma appended (session._wrap_buffer).
        self._rec_feed = None
        self._rec_chroma = None
        self._rec_caps = None                       # None = the recorder appsrc takes the source's caps
        # A 16-bit source stored through the 8-bit recorder (gray16_split): the mode for the sidecar, the
        # frame transform, and the size of the 8-bit frame the recorder is fed (None = the source's).
        self._split_mode = "off"
        self._splitter = None
        self._rec_frame_bytes = None
        self._layout: Optional[FrameLayout] = None   # how the source's frames lie in memory (build)
        self._unixfd_caps = ""
        self._colorimetry: Optional[str] = None      # of the YUV frames on the live outputs (_follow_colorimetry)
        self._short_frames = 0
        self._nv12_probe = rec.probe_nv12_feed      # swapped for a stub by the unit tests (it runs the encoder)
        self._vconv_probe = rec.probe_videoconvert_feed    # likewise: the split's second choice of feed
        self._chroma_blocks = {}                    # (width, height) -> recorder.ChromaBlock, built once
        self._settings_generation = uuid.uuid4().hex
        self._settings_revision = 0
        self._settings_view = None
        self._session_desc_probe = None             # the session pipeline description, dry-run at build
        # A recorder ERROR ends its SESSION, not the process -- unless nobody could ever re-activate it
        # (boot-active with no control plane), where today's "disk full must not look clean" non-zero
        # exit is kept. main.py sets this from the deploy shape.
        self.session_error_fatal = False
        self.on_session_ended = None                # lifecycle hook: an UNCOMMANDED close (error)
        self.on_session_progress = None             # lifecycle hook: the open session moved on (a file
        #                                             boundary, or the periodic tick) -- republish, no transition
        self._progress_timer = None                 # GLib source id of the tick while a session is open
        # health.HealthMonitor (main.py sets it; None = health off): each recording session opens a
        # window on it and its summary lands in the session's JSON (docs/HEALTH.md).
        self.health = None

    @property
    def reconnecting(self) -> bool:
        return self._reconnecting

    @property
    def frame_rate(self) -> float:
        """The rate the pipeline was built for (0.0 before build)."""
        return self._fps

    # ---- build -------------------------------------------------------------
    @staticmethod
    def _shm_size(endpoint, unit_bytes: int) -> int:
        return endpoint.shm_size if endpoint.shm_size > 0 else max(unit_bytes * 8, 1 << 20)

    @staticmethod
    def _ensure_socket_dir(path: str) -> None:
        d = os.path.dirname(path)
        if d:
            os.makedirs(d, exist_ok=True)

    @staticmethod
    def _clear_stale_socket(path: str, what: str) -> None:
        """Remove a leftover AF_UNIX socket file before a sink tries to bind it.

        An unclean exit -- SIGKILL, OOM, power loss on a vehicle -- leaves the socket FILE behind;
        the kernel does not reap it. The transport volume is external and per-sensor
        (cam_<name>_sock), so it outlives the container, and the next start finds the corpse.

        Both sinks are broken by that, differently, and the SHM one is worse because it is silent:

          unixfdsink  refuses to rebind and the element fails to start -- loud, and already handled
                      here since June.
          shmsink     does NOT fail. GStreamer's shmpipe answers bind() EADDRINUSE by retrying with
                      a numeric suffix, so it quietly binds `<path>.0`, reports a successful state
                      change, and serves frames there -- while every consumer keeps dialling the
                      CONFIGURED `<path>`, a stale file with no listener. The core runs, records and
                      reports healthy; the bridges simply never receive another frame until someone
                      deletes the file by hand. Measured: configured /tmp/cam/frames, actually bound
                      /tmp/cam/frames.0, state change OK, no warning of any kind.

        Safe here because each sensor owns its own socket volume and the core is the sole writer of
        these paths. Do not copy this to a path something else might legitimately be serving."""
        try:
            # lexists, not exists: a DANGLING symlink must go too -- bind() still answers EADDRINUSE
            # through it, while exists() follows the link and reports False.
            if os.path.lexists(path):
                log.warning("removing a stale %s socket at %s (left by an unclean exit)", what, path)
                os.unlink(path)
        except OSError as e:
            # Not a warning. If the corpse stays (a directory at the path, a permission problem),
            # shmsink silently binds <path>.0 and every consumer dials a dead path -- the exact
            # failure this guard exists to prevent, back with a log line nobody reads. Refuse to
            # start instead; the config is wrong.
            log.error("cannot clear the %s socket path %s: %s -- refusing to start (shmsink would "
                      "silently bind %s.0 and every consumer would dial a dead path)", what, path, e, path)
            raise

    def build(self) -> str:
        Gst.init(None)
        _x, _y, width, height = self.source.geometry()
        pf = self.source.pixel_format()
        self._gst_format, self._bits, self._bayer, packed, self._is_color = parse_pixel_format(pf)
        self._width, self._height = int(width), int(height)
        if packed:
            raise ValueError(f"pixel format {pf} packs its pixels across byte boundaries, which nothing here "
                             f"unpacks; set the camera to the unpacked format")

        # a playback source knows its real delivered rate (e.g. replay: sidecar median);
        # an explicit camera.frame_rate still wins
        fps = self.cfg.camera.frame_rate or self.source.delivered_frame_rate
        framerate = f"{int(round(fps))}/1" if fps else "0/1"
        self._frame_interval_ns = int(1_000_000_000 / fps) if fps else 1_000_000
        caps = (f"video/x-raw,format={self._gst_format},width={self._width},"
                f"height={self._height},framerate={framerate}")
        self._image_size = bytes_per_frame(self._gst_format, self._width, self._height)
        self._layout = FrameLayout(self._gst_format, self._width, self._height)
        frame_bytes = self._layout.size      # the live outputs carry padded rows
        self._fps = fps
        self._raw_caps, self._framerate = caps, framerate

        main = [
            f'appsrc name=camsrc is-live=true do-timestamp=false format=time{self._feed_appsrc_props()} '
            f'max-bytes={_REC_QUEUE_FRAMES * frame_bytes} caps="{caps}"',
            "queue max-size-buffers=8 name=src_q",
            "tee name=t",
        ]
        branches = []
        is_encoded = self.source.encoded_caps is not None
        self._enc_parser = self.source.encoded_parser if is_encoded else None
        if self.cfg.recording.enabled:
            self._install_recording_plan(self.cfg.recording, self._recording_plan(self.cfg.recording))

        # Stream-copy owns timestamping/accounting in the encoded branch. With no raw
        # outputs, a live decoder would only produce discarded pixels. Recording mode
        # changes between source-copy and re-encoding already require a service restart.
        set_raw_output = getattr(self.source, "set_raw_output_required", None)
        if set_raw_output is not None and not self.source.finite:
            set_raw_output(not self._stream_copy or self.cfg.preview.enabled
                           or self.cfg.transport.raw_endpoint.enabled
                           or self.cfg.transport.plugin_endpoint.enabled)

        raw = self.cfg.transport.raw_endpoint
        if raw.enabled:
            self._ensure_socket_dir(raw.socket_path)
            self._clear_stale_socket(raw.socket_path, "raw video")
            shm = self._shm_size(raw, frame_bytes)
            branches.append(
                f"t. ! queue leaky=downstream max-size-buffers=4 ! "
                f"shmsink socket-path={raw.socket_path} shm-size={shm} "
                f"wait-for-connection=false sync=false")
            log.info("raw video endpoint -> %s (%d-byte shm)", raw.socket_path, shm)

        # camsrc feeds the raw endpoint and the local preview, nothing else: the recorder has its own
        # session pipeline and the plugin transport its own appsrc. With neither consumer (the default
        # config) every frame used to be wrapped -- a full copy -- and pushed through the tee into a
        # fakesink: about 1 ms per 5 MP frame on the capture thread, for nobody. Leave camsrc idle.
        self._discard_main = not raw.enabled and not self.cfg.preview.enabled
        if self.cfg.preview.enabled:
            branches.append(f"t. ! queue leaky=downstream max-size-buffers=4 ! videoconvert ! {self.cfg.preview.sink}")
        else:
            # An idle camsrc never prerolls its sink. Do not wait for a first buffer that will not
            # come: the separate plugin transport must still reach PLAYING.
            async_prop = " async=false" if self._discard_main else ""
            branches.append("t. ! queue leaky=downstream max-size-buffers=4 ! fakesink sync=false" + async_prop)

        chains = [" ! ".join(main) + " " + " ".join(branches)]

        # Plugin transport endpoint: prefer unixfd (native caps + GstBuffer metadata) where the element
        # exists (GStreamer 1.24+), else the shm+header endpoint. A separate appsrc carries the
        # transport caps and metadata. On 1.28+ replay can share pixels or use native pooled copying;
        # live bytes and older runtimes keep the explicit memfd allocation. The plane rides as video/x-bayer,<pattern>
        # (8-bit Bayer) or video/x-raw GRAY8/16 (mono); offset=frame_id, offset_end=abs-ts (PTS stays relative).
        pe = self.cfg.transport.plugin_endpoint
        self._have_unixfd = bool(pe.enabled) and Gst.ElementFactory.find("unixfdsink") is not None
        if self._have_unixfd:
            gi.require_version("GstAllocators", "1.0")
            from gi.repository import GstAllocators
            self._GstAllocators = GstAllocators
            self._fd_alloc = GstAllocators.FdAllocator.new()
            self._unixfd_path = os.path.join(os.path.dirname(pe.socket_path) or "/tmp/cam", "unixfd")
            self._ensure_socket_dir(self._unixfd_path)
            self._clear_stale_socket(self._unixfd_path, "unixfd transport")
            # Downstream encoders derive their GOP from these caps. Advertising the unfiltered
            # source rate stretches a 2 s GOP to 6 s when 24 fps is decimated to 8 fps.
            transport_rate = (Fraction(str(fps)).limit_denominator(1_000_000)
                              / (self._publish_every_n() or 1)) if fps else Fraction(0)
            transport_framerate = f"{transport_rate.numerator}/{transport_rate.denominator}"
            if self._bayer and self._bits <= 8:
                ucaps = (f"video/x-bayer,format={self._bayer},width={self._width},"
                         f"height={self._height},framerate={transport_framerate}")
            else:
                ucaps = (f"video/x-raw,format={self._gst_format},width={self._width},"
                         f"height={self._height},framerate={transport_framerate}")
            self._unixfd_caps = ucaps
            chains.append(
                f'appsrc name=unixfd_src is-live=true do-timestamp=false format=time '
                f'max-bytes={_PUB_QUEUE_FRAMES * frame_bytes} caps="{ucaps}" '
                f'! queue max-size-buffers=8 ! unixfdsink name=unixfd_sink socket-path={self._unixfd_path} sync=false')
            self._consumers = TransportConsumers(self._unixfd_path, frame_bytes, pins_frames=True)
            log.info("plugin transport endpoint (unixfd) -> %s  caps=%s  max_rate=%s%s", self._unixfd_path,
                     ucaps.split(",", 1)[0] + (f",{self._bayer}" if (self._bayer and self._bits <= 8) else ""),
                     pe.max_rate_hz or "unlimited", self._publish_rate_note())
        elif pe.enabled:
            self._ensure_socket_dir(pe.socket_path)
            self._clear_stale_socket(pe.socket_path, "plugin transport")
            shm = self._shm_size(pe, frame_bytes + transport.HEADER_SIZE)
            chains.append(
                f'appsrc name=transport_src is-live=true do-timestamp=false format=time '
                f'max-bytes={_PUB_QUEUE_FRAMES * (frame_bytes + transport.HEADER_SIZE)} '
                f'caps="{transport.CAPS}" ! queue max-size-buffers=8 ! '
                f"shmsink socket-path={pe.socket_path} shm-size={shm} "
                f"wait-for-connection=false sync=false")
            self._consumers = TransportConsumers(pe.socket_path, frame_bytes, pins_frames=False)
            log.info("plugin transport endpoint (shm+header) -> %s (%d-byte shm, max_rate=%s%s)",
                     pe.socket_path, shm, pe.max_rate_hz or "unlimited", self._publish_rate_note())

        desc = "   ".join(chains)   # multiple top-level chains in one pipeline
        log.info("pipeline: %s", desc)
        self.pipeline = Gst.parse_launch(desc)
        self.appsrc = self.pipeline.get_by_name("camsrc")
        self.transport_src = self.pipeline.get_by_name("transport_src")
        self.unixfd_src = self.pipeline.get_by_name("unixfd_src")
        unixfd_sink = self.pipeline.get_by_name("unixfd_sink")
        self._unixfd_pool = (unixfd_sink is not None
                             and unixfd_sink.find_property("min-memory-size") is not None)
        if self.appsrc is None:
            raise RuntimeError("appsrc 'camsrc' not found after parse_launch")
        if self._session_desc_probe:
            # Dry-run the session pipeline so a missing element fails HERE, legibly, as it always has.
            # parse_launch creates the elements in NULL: no file is touched, no encoder is opened.
            log.info("recorder session pipeline: %s", self._session_desc_probe)
            Gst.parse_launch(self._session_desc_probe).set_state(Gst.State.NULL)
        return desc

    def _publish_rate_note(self) -> str:
        """' -> every 3rd frame (8.0 Hz)' for the build log, '' when uncapped / rate unknown."""
        n = self._publish_every_n()
        if not n:
            return ""
        nth = {1: "every frame", 2: "every 2nd frame"}.get(n, f"every {n}th frame" if n != 3 else "every 3rd frame")
        return f" -> {nth} ({self._fps / n:.1f} Hz)"

    # ---- the timestamp-extracting feeder ----------------------------------
    def _publish_every_n(self) -> int:
        """Integer decimation factor for the plugin endpoint's rate cap, or 0 when a factor can't be
        formed (no cap, or the source rate is unknown -> the timestamp gate below).

        ceil(fps / max_rate_hz), so the cap is never EXCEEDED: 24 fps capped at 10 Hz publishes every
        3rd frame (8 Hz), at 12 Hz every 2nd (12 Hz). Every-Nth is the only decimation with EVEN
        spacing -- the timestamp gate on a 24 fps source at 10 Hz alternated 2- and 3-frame gaps
        (91 / 136 ms) whenever arrival jitter nudged a pair over the 100 ms threshold, which a browser
        renders as visible judder at a nominal '10 fps'. Pick a cap that divides the source rate."""
        rate = self.cfg.transport.plugin_endpoint.max_rate_hz
        if rate <= 0 or not self._fps or self._fps <= 0:
            return 0
        return max(1, math.ceil(self._fps / rate - 1e-9))

    def _should_publish(self, ts_ns: int) -> bool:
        rate = self.cfg.transport.plugin_endpoint.max_rate_hz
        if rate <= 0:
            return True
        every_n = self._publish_every_n()
        if every_n:
            seq = self._pub_seq
            self._pub_seq += 1
            return seq % every_n == 0
        min_interval = 1_000_000_000.0 / rate
        # `ts_ns < _last_pub_ts` resets the window instead of waiting it out: the source clock CAN
        # step backward (camera clock reset across a reconnect, RTSP epoch change -- the same event
        # _pts_for corrects downstream), and without this the window never reopens again, so the
        # plugin endpoint stops publishing for the REST OF THE RUN. Silently: a skip here happens
        # before the drop accounting, so publish_drops stays 0 and the health line reads "no drops"
        # while both bridges see nothing.
        if (self._last_pub_ts is None or ts_ns < self._last_pub_ts
                or (ts_ns - self._last_pub_ts) >= min_interval):
            self._last_pub_ts = ts_ns
            return True
        return False

    def _note_push_drop(self, publish: bool) -> int:
        if publish:
            self.drops.note_publish_drop()
            return self.drops.publish_drops
        self.drops.note_enqueue_failure()
        return self.drops.enqueue_failures

    def _feed_appsrc_props(self) -> str:
        """Extra properties for the appsrcs that FEED THE RECORDING (camsrc, and the session's recsrc).

        A live camera keeps them block=false: a stalled encoder must drop frames (counted, attested)
        rather than back-pressure the capture thread and grow RAM. A FINITE (playback) source is the
        opposite case -- the data is already on disk, there is nothing to lose by waiting, and a batch
        reprocess at `speed: 0` promises "as fast as the pipeline drains", which block=false quietly
        turned into "as fast as the reader runs, dropping whatever the encoder can't keep up with".
        block=true makes push-buffer wait for room, so every frame lands. The best-effort publish
        feeds (transport / unixfd) stay non-blocking either way."""
        return " block=true" if getattr(self.source, "finite", False) else ""

    def _queue_full(self, src, nbytes: int, what: str, publish: bool = False) -> bool:
        """True (recording the drop) if `src`'s internal queue can't take nbytes more. appsrc with
        block=false ignores its own max-bytes for queueing purposes (push still returns OK), so this
        check IS the bound: a full queue means downstream stalled -- drop this frame, count it, and
        keep the service alive instead of growing RAM until the OOM killer ends the recording.
        A block=true appsrc (finite source, see _feed_appsrc_props) is never "full" here: its
        push-buffer waits for room instead, which is the whole point."""
        if src.get_property("block"):
            return False
        max_bytes = src.get_property("max-bytes")
        if max_bytes and src.get_property("current-level-bytes") + nbytes > max_bytes:
            n = self._note_push_drop(publish)
            if n % 100 == 1:
                log.warning("%s queue full (downstream stalled); dropped %d frame(s) so far", what, n)
            return True
        return False

    def _may_publish(self, src, nbytes: int, what: str) -> bool:
        """Room in the endpoint's queue, and no consumer so far behind that the frame would only be
        held for it (consumers.py). A frame refused here is a counted publish drop."""
        full = self._queue_full(src, nbytes, what, publish=True)
        if self._consumers is None or self._consumers.admit(blocked=full):
            return not full
        if not full:
            self._note_push_drop(True)
        return False

    def _push_checked(self, src, buf, what: str, publish: bool = False) -> bool:
        """push-buffer + FlowReturn check (flushing/EOS race), with the same drop accounting."""
        ret = src.emit("push-buffer", buf)
        if ret != Gst.FlowReturn.OK:
            self._note_push_drop(publish)
            log.warning("%s push-buffer -> %s (frame received but not enqueued)", what, ret)
            return False
        return True

    def _pts_for(self, stamp: FrameStamp, own: bool = True) -> int:
        """The buffer PTS for `stamp`: computed ONCE per frame, shared by every branch that carries
        it, and the ONLY writer of the time base.

        Both callbacks of a stream-copy source are handed the SAME FrameStamp for a frame (the
        source correlates them on a pre-tee probe, see sources.gstbase), so memoizing on frame_id
        makes the recording (_on_encoded) and the consumer path (_on_frame) agree by construction --
        and, critically, stops the BEST-EFFORT decode branch from moving the time base the RECORDING
        rides on. That was a real defect: a decode-branch parser re-times buffers (jpegparse does
        this to MJPEG), so _stamp_for misses and reuses the newest stamp; two such frames in a row
        look like a backward step, the old code rebased _base_ts, and every subsequent recorded
        frame's PTS was permanently one frame interval too large -- cumulatively, while nothing was
        wrong with the recording branch at all.

        Discontinuities are absorbed into a skew rather than the base, and the check is TWO-SIDED:
        backward/repeated stamps (a camera clock reset across a reconnect) and forward clock-SOURCE
        changes (_MAX_PTS_JUMP_NS) both have to be corrected, or the muxer gets a PTS it can't use.
        The lock is what makes the shared state safe across the two feeder threads -- _base_ts was
        previously mutated outside it, which is exactly what _base_lock existed to prevent.

        `own` says whether the caller FEEDS THE RECORDING. Only that caller may move the shared
        state (base, skew, last pts, memo). On a stream-copy source the best-effort decode branch
        (_on_frame) passes own=False and only READS: a memo hit when the recording branch has already
        been here, else the plain arithmetic with no side effects. Otherwise the two feeder threads
        race for the timeline: the decode branch's _stamp_for miss returns the NEWEST pre-tee stamp,
        one the recording branch may not have delivered yet, and a rebase it triggers lands on frames
        the recording sees later -- the one-interval shift again, through a different door.

        The memo is keyed on (frame_id, timestamp_ns), NOT frame_id alone: ids recycle without a
        reconnect (a playback source looping a run repeats them every cycle; a camera-side block-id
        reset need not drop the control channel), and a memo hit returns BEFORE the monotonicity
        guard. The stamp disambiguates; both callbacks of a stream-copy source share the SAME
        FrameStamp object, so they still agree by construction."""
        key = (stamp.frame_id, stamp.timestamp_ns)
        with self._base_lock:
            memo = self._pts_memo.get(key)
            if memo is not None:
                return memo
            if not own:
                # read-only view for the best-effort branch; the recording branch defines the base
                if self._base_ts is None:
                    return 0
                return max(0, stamp.timestamp_ns - self._base_ts + self._pts_skew)
            if self._base_ts is None:
                self._base_ts = stamp.timestamp_ns   # the session writes its header on its first frame
            pts = stamp.timestamp_ns - self._base_ts + self._pts_skew
            if self._last_pts is not None:
                delta = pts - self._last_pts
                if delta <= 0 or delta > _MAX_PTS_JUMP_NS:
                    # Absorb the step into the skew, NOT a per-frame clamp: clamping stacks every
                    # affected frame at the same PTS (matroskamux then drops or reorders them), while
                    # a skew keeps all LATER frames continuous too.
                    target = self._last_pts + self._frame_interval_ns
                    self._pts_skew += target - pts
                    self._note_pts_rebase(delta)
                    pts = target
            if pts < 0:
                pts = 0
            self._last_pts = pts
            self._pts_memo[key] = pts
            while len(self._pts_memo) > _PTS_MEMO_FRAMES:
                self._pts_memo.popitem(last=False)   # bounded; evict oldest
            return pts

    def _note_pts_rebase(self, delta_ns: int) -> None:
        """Count + (throttled) log a PTS rebase. Counted so the sidecar's drop summary attests that
        the recorded timeline was corrected -- an operator reading pts_ns back as absolute time needs
        to know. Throttled because a discontinuity usually arrives as a BURST (a decoder queue
        draining with duplicate stamps), which at frame rate would bury the rest of the run."""
        self.drops.note_pts_rebase()
        now = time.monotonic()
        if now - self._pts_warn_last >= 5.0:
            self._pts_warn_last = now
            log.warning("timestamp discontinuity (%s %.3fs); rebased PTS to stay monotonic -- the true "
                        "per-frame timestamp is still recorded in the sidecar CSV (%d rebase(s) so far)",
                        "backward/repeated" if delta_ns <= 0 else "forward jump",
                        abs(delta_ns) / 1e9, self.drops.pts_rebases)

    def _account(self, stamp: FrameStamp) -> None:
        """Per-frame accounting on the path that FEEDS THE RECORDING -- _on_frame for raw / re-encode
        sources, _on_encoded for a stream-copy source: frame-id gap detection (+ a first-frames
        provenance eyeball). Runs whether or not a session is open, because a source gap is LINK
        health and must be seen while inactive too. The sidecar row itself is written by
        RecordingSession.push(), under the session lock, so the CSV stays 1:1 with what the muxer
        received. Deliberately NOT the best-effort decode branch of a stream-copy source -- a leaky
        decode drop there is expected (not a lost frame) and must not trip drop warnings."""
        if self.source.take_discontinuity():
            self.drops.resync()   # a replay's next session: its ids continue from elsewhere, nothing was lost
        gap = self.drops.observe_frame(stamp.frame_id)
        if gap:
            log.warning("frame-id gap: %d frame(s) lost before fid=%s (source/link drop; %d missing total)",
                        gap, stamp.frame_id, self.drops.frames_missing)
        if self._n_pushed < 5:  # quick eyeball; full per-frame data is in the CSV
            d_cc = (stamp.chunk_ns - stamp.camera_ns) if stamp.chunk_ns is not None else None
            d_sc = (stamp.system_ns - stamp.chunk_ns) if stamp.chunk_ns is not None else None
            log.info("ts[fid=%s] src=%s chunk=%s camera=%s system=%s  chunk-camera=%s system-chunk=%s",
                     stamp.frame_id, stamp.source.value, stamp.chunk_ns, stamp.camera_ns,
                     stamp.system_ns, d_cc, d_sc)
        self._n_pushed += 1

    def _on_frame(self, stamp: FrameStamp, frame_bytes: FramePayload) -> None:
        """Source callback (runs on the source's feeder thread): a resolved timestamp + clean image
        bytes or a GstFrame. Set PTS/offset, push to the main appsrc (tee -> raw / preview),
        feed the open recording session, and -- rate-limited -- the plugin transport endpoint.

        For a stream-copy (encoded) source this is the BEST-EFFORT decode branch: it feeds live
        consumers only (the recording rides the encoded branch -> _on_encoded). So the recording feed
        and its accounting (_account) run here ONLY for raw / re-encode sources; for stream-copy they
        live in _on_encoded, so leaky decode drops never desync the sidecar."""
        if self._stopping:
            return   # draining for EOS; stop feeding the pipeline
        sess = self._session   # read ONCE: None while inactive, and once a close has begun
        if self._layout is not None and not self._layout.accepts(len(frame_bytes)):
            self._refuse_short_frame(stamp, len(frame_bytes), recording=sess is not None and not self._stream_copy)
            return
        # stream-copy: this branch is best-effort consumer pixels; the recording (_on_encoded) owns
        # the timeline and this call must not move it -- see _pts_for.
        pts = self._pts_for(stamp, own=not self._stream_copy)

        # The live outputs carry GStreamer's row layout and the source's colorimetry: all a consumer has to
        # go by is the caps, or the header. Most widths need no padding, and then this is the same object.
        publish = self._should_publish(stamp.timestamp_ns)
        live = frame_bytes
        plugins_read = publish and (self.unixfd_src is not None or self.transport_src is not None)
        if self._layout is not None and (plugins_read or not self._discard_main):
            live = self._layout.pad(frame_bytes)
            self._follow_colorimetry()

        # camsrc feeds the consumer tee (raw endpoint / preview) -- best-effort now that the recorder
        # rides its own session pipeline, so a stall here is a publish drop, not a recording loss.
        if not self._discard_main and not self._queue_full(
                self.appsrc, len(live), "camsrc", publish=True):
            self._push_checked(self.appsrc, _new_buffer(live, pts, stamp.frame_id), "camsrc", publish=True)

        # The recording feed (raw / re-encode): the open session's private appsrc, CFA-tiled when
        # configured (the tee above keeps the mosaic for transport/preview/raw). Same PTS/frame_id.
        if sess is not None and not self._stream_copy:
            self._feed_recording(sess, stamp, pts, frame_bytes)

        # Plugin transport endpoint, rate-limited before allocation/copying. Carry frame_id in
        # .offset and the absolute PTP
        # capture time in .offset_end (an absolute-ns PTS would stall downstream flow). PTS stays
        # relative. JP6 (no unixfd): the legacy shm+header endpoint.
        if publish:
            self._publish_transport(stamp, live, pts)

        if not self._stream_copy:
            self._account(stamp)   # raw / re-encode: THIS path is the recording feed

    def _follow_colorimetry(self) -> None:
        """Label the live outputs with what the source says about its YUV frames, before the first of them
        goes out and again should it change. Without a label a consumer has to guess from the picture height,
        and gets the contrast or the hues wrong for a camera that sends anything else (all MJPEG, for one)."""
        text = getattr(self.source, "colorimetry", None) if self._layout.yuv else None
        if text == self._colorimetry:
            return
        self._colorimetry = text
        log.info("live outputs: colorimetry %s", text or "not stated")
        for src, caps in ((self.appsrc, self._raw_caps), (self.unixfd_src, self._unixfd_caps)):
            if src is not None:
                src.set_property("caps", Gst.Caps.from_string(
                    caps + (f",colorimetry=(string){text}" if text else "")))

    def _running_time(self) -> Optional[int]:
        """The consumer pipeline's running time now; None before it plays."""
        t = self.pipeline.get_current_running_time() if self.pipeline is not None else Gst.CLOCK_TIME_NONE
        return None if t == Gst.CLOCK_TIME_NONE else t

    def _transport_pts(self, pts: int, *, held: bool) -> int:
        """Preview PTS advances with elapsed wall time for finite/playback sources, independent
        of historical capture time, playback speed and gaps. Live sources retain source timing.

        A HELD frame -- the same frame re-published while the source stands still: paused,
        finished, the release gate, a silent gap (_still_tick) -- advances by the wall time since
        the previous publish. Sent with its original PTS it is a REPEATED timestamp on the wire:
        on unixfd the buffer PTS goes straight through to the bridge's encoder, webrtcsink emits
        the same RTP timestamp again, the browser drops it as a duplicate and decodes nothing new,
        and the dashboard's stall watchdog cycled the WebRTC session every ~20 s for as long as
        the hold lasted (a paused or finished `rig replay`). The headered-shm path never showed it
        because the bridge's PtsTracker re-times that transport itself.

        Using wall time for BOTH held and real playback frames avoids adding a recorded gap
        again after held frames already filled it. The recording feed and camsrc keep the plain
        source PTS (_pts_for); capture timestamps in plugin metadata also remain unchanged.

        Every publish is placed on the pipeline's running time. unixfd carries a PTS between processes
        as clock time, and a consumer drops what is older than its own start (GStreamer >= 1.28.10;
        earlier ones delivered it with PTS 0). A timeline that began at 0 with the first frame lagged
        by the time the source took to open, or by an outage _pts_for had absorbed, and a consumer that
        joined got nothing for that long. Live capture keeps the source's spacing, never ahead of the
        clock (a consumer that syncs to it would wait) and at most _MAX_TRANSPORT_LAG_NS behind."""
        now = time.monotonic()
        with self._tpts_lock:
            running = self._running_time()
            if getattr(self.source, "finite", False):
                # A replay's capture clock is historical and can run at 0.5x/2x or jump over a
                # gap already filled by held frames. Feeding it to RTP double-counts those gaps
                # and makes the browser accumulate playout delay. Preview PTS follows elapsed
                # wall time; the capture stamp and recording PTS remain untouched.
                tpts = (self._tpts_last + max(int((now - self._tpts_last_mono) * 1e9), 1)
                        if self._tpts_last is not None else running or 0)
            elif held and self._tpts_last is not None:
                tpts = self._tpts_last + max(int((now - self._tpts_last_mono) * 1e9), 1)
            else:
                tpts = pts + self._tpts_shift_ns
                if self._tpts_last is not None and tpts <= self._tpts_last:
                    tpts = self._tpts_last + self._frame_interval_ns   # a source step back: keep advancing
                if running is not None and (self._tpts_last is None or not
                                            0 <= running - tpts <= _MAX_TRANSPORT_LAG_NS):
                    tpts = max(running, (self._tpts_last or 0) + 1)
            self._tpts_shift_ns = tpts - pts
            self._tpts_last = tpts
            self._tpts_last_mono = now
            return tpts

    def _publish_transport(self, stamp: FrameStamp, frame_bytes: FramePayload, pts: int, *,
                           held: bool = False) -> None:
        """One frame to the plugin transport endpoint (unixfd or shm+header). Remembers it as the
        HELD frame: a paused/finished playback re-publishes it (_still_tick, held=True) so a
        consumer that attaches late -- a bridge restarted behind the core, a viewer opening the
        page -- still gets a picture and its caps, instead of nothing until release. `pts` is the
        SOURCE PTS; what goes on the wire is _transport_pts, fresh on every publish."""
        self._still = (stamp, frame_bytes, pts)
        self._still_pushed_mono = time.monotonic()
        tpts = self._transport_pts(pts, held=held)
        if True:
            try:
                if self.unixfd_src is not None:
                    # bound check BEFORE the memfd: no point paying the copy for a frame we then drop
                    if self._may_publish(self.unixfd_src, len(frame_bytes), "unixfd transport"):
                        if isinstance(frame_bytes, GstFrame) and self._unixfd_pool:
                            # Shared decoder/converter allocations pass straight through. If
                            # upstream declined that allocator, 1.28 copies in C into its pool.
                            ubuf = frame_bytes.to_buffer(tpts, stamp.frame_id)
                        else:
                            # Byte payloads and older unixfd runtimes still need a memfd copy.
                            fd = os.memfd_create("cam", 0)
                            try:
                                os.ftruncate(fd, len(frame_bytes))
                                if isinstance(frame_bytes, GstFrame):
                                    frame_bytes.write_to_fd(fd)
                                else:
                                    os.pwrite(fd, frame_bytes, 0)
                                mem = self._GstAllocators.FdAllocator.alloc(
                                    self._fd_alloc, fd, len(frame_bytes),
                                    self._GstAllocators.FdMemoryFlags.NONE)
                            except Exception:
                                os.close(fd)   # allocation did not transfer ownership
                                raise
                            ubuf = Gst.Buffer.new()
                            ubuf.insert_memory(-1, mem)
                            ubuf.pts = tpts
                            ubuf.offset = stamp.frame_id
                        ubuf.offset_end = stamp.timestamp_ns
                        self._push_checked(self.unixfd_src, ubuf, "unixfd transport", publish=True)
                elif self.transport_src is not None:
                    hdr = transport.FrameHeader(
                        timestamp_ns=stamp.timestamp_ns, frame_id=stamp.frame_id,
                        width=self._width, height=self._height,
                        pixfmt=self._gst_format, ts_source=stamp.source.value,
                        colorimetry=colorimetry_numbers(self._colorimetry)).pack()
                    if not self._may_publish(self.transport_src, len(hdr) + len(frame_bytes), "shm transport"):
                        return
                    if isinstance(frame_bytes, GstFrame):
                        buf = frame_bytes.to_buffer(tpts, stamp.frame_id, prefix=hdr)
                        self._push_checked(self.transport_src, buf, "shm transport", publish=True)
                    else:
                        payload = hdr + frame_bytes
                        self._push_checked(self.transport_src, _new_buffer(payload, tpts, stamp.frame_id),
                                           "shm transport", publish=True)
            except Exception as e:
                # The plugin endpoint is best-effort: a per-frame publish failure (e.g. a
                # TransportError for a pixel format the header can't carry, or a memfd
                # failure) must never escape past the _account below -- that would kill
                # drop detection and leave the sidecar empty while the recording continues.
                self.drops.note_publish_drop()
                now = time.monotonic()
                if now - self._pub_err_last >= 5.0:
                    self._pub_err_last = now
                    log.warning("plugin transport publish failed (throttled 5s): %s", e)

    def _still_tick(self) -> bool:
        """~1 Hz on the main loop for a playback source: whenever nothing reached the plugin
        transport for ~1 s -- held (paused / finished) OR playing through silence (a lead-in
        before the first recorded frame, a gap between sessions) -- re-publish the last frame.
        A bridge that attaches during the silence still negotiates and advertises. Never the
        recorder (it is not a new frame); a feeder publishing at any real rate keeps this idle.
        Each re-publish carries a FRESH transport PTS (_transport_pts): the same pixels, but never
        the same timestamp twice on the wire."""
        if self._stopping:
            return False
        pb = getattr(self.source, "playback", None)
        if pb is None or self._still is None:
            return True
        # The plugin transport also feeds ROS consumers. A preview refresh would
        # become an extra historical Image during gaps or after completion. The
        # coordinated timeline must contain only the recorded frames.
        if getattr(pb, "coordinated", False):
            return True
        if time.monotonic() - self._still_pushed_mono < 0.9:
            return True
        stamp, frame_bytes, pts = self._still
        self._publish_transport(stamp, frame_bytes, pts, held=True)   # fresh transport PTS each time
        return True

    def _on_encoded(self, stamp: FrameStamp, enc_bytes: bytes, caps_str: str = None) -> None:
        """Encoded-source callback (parallel to on_frame, SAME per-frame stamp): the stream-copy
        recording feed. Pushes the delivered bitstream to the open session with a stamp-derived PTS,
        so the .mkv aligns with the sidecar + the raw consumer path. No decode/re-encode -- byte-exact
        to delivery. The session applies the negotiated caps (stream-format + codec_data) itself."""
        if self._stopping or not self._stream_copy:
            return   # a forced re-encode records via _on_frame, which then owns the timeline
        # ALWAYS derive the PTS here, session or not: this branch OWNS the timeline (_pts_for), and
        # _on_frame's read-only view would return 0 for every consumer frame until the base exists.
        pts = self._pts_for(stamp)
        sess = self._session
        if sess is not None:
            self._feed_recording(sess, stamp, pts, enc_bytes, caps_str)
        # stream-copy: the encoded branch IS the recording -> account here, NOT on the best-effort
        # decode branch (_on_frame), so the RTCP->NTP provenance stays complete under decode-branch load.
        self._account(stamp)

    def _refuse_short_frame(self, stamp: FrameStamp, size: int, *, recording: bool) -> None:
        """A frame with bytes missing. Recorded, it would be a blank picture that counts as a good one."""
        self._short_frames += 1
        if self._short_frames % 100 == 1:
            log.error("the camera delivered %d bytes for a %s %dx%d frame of %d; dropped %d such frame(s) so far",
                      size, self._gst_format, self._width, self._height, self._layout.packed_size,
                      self._short_frames)
        if recording:
            self._note_push_drop(publish=False)
        if not self._stream_copy:
            self._account(stamp)

    def _feed_recording(self, sess, stamp: FrameStamp, pts: int, payload: FramePayload,
                        caps_str: str = None) -> bool:
        """Push one frame into the open session (CFA-tiled when configured). DROPPED = the recording
        feed could not take it: counted as an enqueue failure, the recording's own loss counter.
        SKIPPED (closing / waiting for a sync point) is not a loss and is not counted here."""
        tiler = getattr(sess, "recording_tiler", self._splitter or self._tiler)
        if tiler is not None:
            try:
                payload = bytes(payload) if isinstance(payload, GstFrame) else payload
                payload = tiler(self._layout.pack(payload) if self._layout is not None else payload)
            except Exception as e:   # noqa: BLE001 -- a frame the transform cannot take (wrong size)
                # is a recording loss, never a reason to take the capture thread and the transport down
                n = self._note_push_drop(publish=False)
                if n % 100 == 1:
                    log.error("recording transform refused a frame (session %d): %s; dropped %d so far",
                              getattr(sess, "index", 0), e, n)
                return False
        r = sess.push(payload, pts, stamp, caps_str)
        if r is PushResult.DROPPED:
            n = self._note_push_drop(publish=False)
            if n % 100 == 1:
                log.warning("recording feed full (session %d stalled); dropped %d frame(s) so far",
                            sess.index, n)
        return r is PushResult.OK

    def _session_header(self, stamp: FrameStamp, pts: int, sess) -> SidecarHeader:
        """The sidecar header for a session, written on its first recorded frame. base_timestamp_ns is
        the PROCESS base (so pts_ns = timestamp_ns - base holds across sessions); the session's own
        first frame is recorded alongside."""
        _x, _y, width, height = self.source.geometry()
        prov = self.source.provenance() if hasattr(self.source, "provenance") else {}
        from .recorder import x264_settings
        cfg = getattr(sess, "recording_config", self.cfg.recording)
        enc = getattr(sess, "recording_encoder", self._rec_enc)
        return SidecarHeader(
            created_unix_s=time.time(),
            base_timestamp_ns=int(self._base_ts),
            timestamp_source=self.source.active_timestamp_source,
            ptp_synced=self.source.ptp_locked,
            pixel_format=self.source.pixel_format(),
            bayer_pattern=cfg.bayer_pattern or self._bayer,
            bits_per_pixel=self._bits,
            width=int(width),
            height=int(height),
            tick_frequency_hz=self.source.tick_frequency_hz,
            cfa_tile_mode=getattr(sess, "recording_tile_mode", self._tile_mode),
            session_index=sess.index,
            session_prefix=sess.prefix,
            first_pts_ns=int(pts),
            first_frame_id=int(stamp.frame_id),
            first_timestamp_ns=int(stamp.timestamp_ns),
            replay_of=prov.get("replay_of"),
            replay_epoch_unix_ns=prov.get("replay_epoch_unix_ns"),
            replay_proxies=prov.get("replay_proxies"),
            recording_encoder=enc or None,
            recording_lossy=(enc == "x264") if enc not in (None, "", "stream-copy") else None,
            recording_colorimetry=rec.luma_colorimetry(enc, self._is_color),
            recording_feed=getattr(sess, "recording_feed", self._rec_feed),
            gray16_split_mode=getattr(sess, "gray16_split_mode", self._split_mode),
            recording_settings=x264_settings(cfg) if enc == "x264" else None,
            recording_settings_file=getattr(sess, "settings_path", None),
        )

    def _luma_feed(self, cfg, enc: str, width: int, height: int):
        """How a mono/Bayer plane reaches the hardware lossless encoder: "nv12", "videoconvert", or None
        when the question does not arise (another encoder, colour). NV12 is used when asked for outright
        or when the probe has PROVEN it on this host at this geometry; anything short of a pass keeps
        the videoconvert feed, i.e. the behaviour of every release before the feed existed."""
        if enc != "hw-hevc-lossless" or self._is_color:
            return None
        want = rec.normalize_feed(getattr(cfg, "nvenc_feed", "auto"))
        if want == "videoconvert":
            return "videoconvert"
        if not rec.nv12_geometry_ok(width, height):
            log.info("recorder: %dx%d cannot be fed as NV12 (needs width %% 4 == 0 and an even height); "
                     "using the videoconvert feed", width, height)
            return "videoconvert"
        if want == "nv12":
            return "nv12"
        return "nv12" if self._nv12_probe(width, height, cfg) else "videoconvert"

    def _describe_recorder(self, cfg, loc: str, feed, split: bool = False):
        """(fragment, resolved encoder) for the recorder as planned: `feed` is _luma_feed's answer, and
        with `split` the recorder is described for the 8-bit frame a 16-bit source is stored as."""
        extra = {"luma_feed": "nv12"} if feed == "nv12" else {}
        bits, color = (8, False) if split else (self._bits, self._is_color)
        desc, enc = self._recorder_desc(cfg, bits, loc, self._fps, color, self._enc_parser, **extra)
        if enc == "x265-lossless" and (self._width % 2 or self._height % 2):
            log.warning("recorder: x265-lossless needs even width and height (%dx%d); using ffv1, which is "
                        "lossless too", self._width, self._height)
            return self._recorder_desc(replace(cfg, encoder="ffv1"), bits, loc, self._fps, color,
                                       self._enc_parser)
        return desc, enc

    def _split_plan(self, cfg, loc: str):
        """Can this 16-bit source be stored through the 8-bit lossless recorder (gray16_split)? Returns
        (fragment, encoder, feed) or None, in which case the 16-bit frame is recorded as it always was.

        The split only ever sits in front of a lossless 8-bit encoder, where one wrong code in the high
        half would be 256 counts: the hardware encoder behind a feed PROVEN bit-exact on this host at
        the split geometry, or x265-lossless when that is the encoder configured. `auto` never picks a
        CPU encoder for it: without the hardware it stays FFV1.

        Two feeds can carry it. NV12 from the feeder is the cheap one and is asked first. Where the
        VIC alters NV12 (it clamps the plane at 235 on R36), the videoconvert feed is asked next:
        videoconvert builds the encoder's NV24 on the CPU and the VIC only uploads it -- more work a
        frame than NV12, still a fraction of FFV1.

        The proof is never waived here. `nvenc_feed: nv12` takes the feed on trust for an 8-bit camera
        whose geometry somebody qualified; the split runs at twice that width, which nobody did. The
        same goes for the videoconvert feed, qualified at 8-bit camera geometries only."""
        if (self._bits <= 8 or self._gst_format not in ("GRAY16_LE", "GRAY16_BE")
                or self._is_color or self._enc_parser):
            return None                      # the knob is about 16-bit mono/Bayer frames; nothing to say
        if not gray16_split.geometry_ok(self._width, self._height):
            log.warning("recorder: gray16_split needs even width and height (%dx%d); recording the 16-bit "
                        "frame unsplit", self._width, self._height)
            return None
        desc, enc = self._describe_recorder(cfg, loc, None, split=True)
        if enc == "x265-lossless":
            return desc, enc, None
        if enc != "hw-hevc-lossless":
            log.info("recorder: gray16_split needs an 8-bit lossless encoder (hw-hevc-lossless, or an "
                     "explicit x265-lossless); %r resolves to %s here, so the 16-bit frame is recorded "
                     "unsplit", cfg.encoder, enc)
            return None
        # (an even width, checked above, is all either feed needs of 2 * width)
        width = 2 * self._width
        if rec.normalize_feed(getattr(cfg, "nvenc_feed", "auto")) == "videoconvert":
            why = "switched off (recording.nvenc_feed)"
        elif self._nv12_probe(width, self._height, cfg) is not True:
            why = "not proven bit-exact"
        else:
            desc, enc = self._describe_recorder(cfg, loc, "nv12", split=True)
            return desc, enc, "nv12"
        if self._vconv_probe(width, self._height, cfg) is True:
            log.info("recorder: gray16_split uses the videoconvert feed (the NV12 feed is %s)", why)
            return desc, enc, "videoconvert"
        log.warning("recorder: gray16_split needs a feed proven bit-exact at %dx%d on this host: the NV12 "
                    "feed is %s and the videoconvert feed is not proven; recording the 16-bit frame unsplit",
                    width, self._height, why)
        return None

    def _recording_plan(self, cfg):
        """Resolve a candidate without changing the live source or consumer pipelines."""
        loc = f"{cfg.output_dir.rstrip('/')}/{cfg.name_prefix}"
        split_mode = gray16_split.normalize_mode(getattr(cfg, "gray16_split", "off"))
        split = self._split_plan(cfg, loc) if split_mode != "off" else None
        if split is not None:
            desc, enc, feed = split
            width, height, big = self._width, self._height, self._gst_format == "GRAY16_BE"
            return SimpleNamespace(desc=desc, encoder=enc, tile_mode="off", tiler=None, feed=feed,
                                   split_mode=split_mode,
                                   splitter=lambda b: gray16_split.split(b, width, height, big))
        desc, enc = self._describe_recorder(cfg, loc, None)
        if enc == "x264" and (self._width % 2 or self._height % 2):
            raise ValueError("recording.encoder=x264 requires even width and height for 4:2:0; use ffv1 for this geometry")
        feed = self._luma_feed(cfg, enc, self._width, self._height) if self._bits <= 8 else None
        if feed == "nv12":
            desc, enc = self._describe_recorder(cfg, loc, feed)
        mode, tiler = "off", None
        if self._bayer and self._bits <= 8 and enc not in ("x264", "stream-copy"):
            from . import bayer_tile
            mode = bayer_tile.normalize_mode(cfg.bayer_tile)
            if mode != "off":
                if self._width % 2 or self._height % 2:
                    raise ValueError("Bayer tiling requires even width and height")
                pattern, width, height = self._bayer, self._width, self._height
                tiler = lambda b: bayer_tile.tile_cfa(b, width, height, mode, pattern)
        if self._bayer and enc == "x264":
            log.warning("recorder: lossy H.264 records an approximate Bayer mosaic; CFA tiling is disabled")
        return SimpleNamespace(desc=desc, encoder=enc, tile_mode=mode, tiler=tiler, feed=feed,
                               split_mode="off", splitter=None)

    def _feed_shape(self, plan):
        """What the recorder appsrc is fed under `plan`: (caps, or None for the source's; bytes of the
        frame the feeder pushes, before any chroma; the chroma block, or None)."""
        split = getattr(plan, "split_mode", "off") != "off"
        width = 2 * self._width if split else self._width
        frame_bytes = width * self._height if split else self._image_size
        if getattr(plan, "feed", None) == "nv12":
            key = (width, self._height)
            chroma = self._chroma_blocks.get(key)
            if chroma is None:
                chroma = self._chroma_blocks[key] = rec.ChromaBlock(*key)
            return rec.nv12_feed_caps(width, self._height, self._framerate), frame_bytes, chroma
        if split:
            return (f"video/x-raw,format=GRAY8,width={width},height={self._height},framerate={self._framerate}",
                    frame_bytes, None)
        return None, frame_bytes, None

    def _install_recording_plan(self, cfg, plan):
        desc, enc, mode, tiler = plan.desc, plan.encoder, plan.tile_mode, plan.tiler
        self.cfg.recording = cfg
        self._rec_enc, self._tile_mode, self._tiler = enc, mode, tiler
        self._rec_feed = plan.feed
        self._split_mode, self._splitter = plan.split_mode, plan.splitter
        self._rec_caps, self._rec_frame_bytes, self._rec_chroma = self._feed_shape(plan)
        self._stream_copy = enc == "stream-copy"
        self._session_desc_probe = self._session_desc(desc)
        # Publish a complete immutable view in one assignment for Zenoh's reader thread.
        encoders = list(settings.CHOICES["encoder"])
        if self._enc_parser:
            encoders = (["auto", "stream-copy"] if self._stream_copy else
                        [e for e in encoders if e not in ("auto", "stream-copy")])
        else:
            encoders.remove("stream-copy")
        requested = settings.requested(cfg)
        # Present canonical choices for legacy YAML booleans/numeric presets. The session audit
        # retains the actual requested config values, including these deployment aliases.
        if requested["bayer_tile"] is True:
            requested["bayer_tile"] = "plain"
        elif requested["bayer_tile"] in (False, None):
            requested["bayer_tile"] = "off"
        level = rec._preset_level(requested["nvenc_preset"])
        requested["nvenc_preset"] = ("disable", "ultrafast", "fast", "medium", "slow")[level] if level is not None else ""
        self._settings_view = {
            "generation": self._settings_generation, "revision": self._settings_revision,
            "requested": requested,
            "resolved": {"encoder": enc, "lossy": None if enc == "stream-copy" else enc == "x264",
                         "bayer_tile": mode, "nvenc_feed": plan.feed, "gray16_split": plan.split_mode,
                         "x264": rec.x264_settings(cfg) if enc == "x264" else None},
            "encoders": encoders,
            "source_mode_fixed": bool(self._enc_parser),
        }

    def recording_settings(self):
        if self._settings_view is None:
            return None
        locked = (not self.cfg.recording.enabled or self._stopping
                  or self._lifecycle != INACTIVE or self._session is not None)
        return {**deepcopy(self._settings_view), "editable": not locked}

    def check_recording_settings(self, expected):
        view = self._settings_view
        if (not isinstance(expected, dict) or view is None
                or expected.get("generation") != view["generation"]
                or type(expected.get("revision")) is not int
                or expected["revision"] != view["revision"]):
            raise ValueError("recording settings changed; refresh and review before retrying")

    def configure_recording(self, request):
        """Main loop only, serialized with activation and finalization. Refuse partial changes."""
        if (not self.cfg.recording.enabled or self._stopping or self._lifecycle != INACTIVE
                or self._session is not None):
            raise ValueError("recording settings are locked; stop recording before changing them")
        if not isinstance(request, dict) or set(request) != {"settings", "expected"}:
            raise ValueError("request must contain settings and expected generation/revision")
        self.check_recording_settings(request["expected"])
        cfg = settings.apply_patch(self.cfg.recording, request["settings"])
        plan = self._recording_plan(cfg)
        if (plan.encoder == "stream-copy") != self._stream_copy:
            raise ValueError("switching between source-copy and re-encoding requires a service restart")
        # Parse/link in NULL before committing; this neither opens a file nor touches live ingest.
        probe = Gst.parse_launch(self._session_desc(plan.desc, plan))
        probe.set_state(Gst.State.NULL)
        if (settings.requested(cfg) == settings.requested(self.cfg.recording)
                and plan.encoder == self._rec_enc and plan.tile_mode == self._tile_mode
                and plan.feed == self._rec_feed and plan.split_mode == self._split_mode):
            return {"ok": True, "noop": True}
        self._settings_revision += 1
        self._install_recording_plan(cfg, plan)
        return {"ok": True}

    # ---- recording sessions (lifecycle activate / deactivate) ---------------
    def _session_desc(self, rec_desc: str, plan=None) -> str:
        """The per-session pipeline: one private appsrc -> the recorder fragment. Raw and CFA-tiled
        share a description (tiling changes bytes, not caps); stream-copy carries the encoded caps; a
        recorder fed NV12, or a 16-bit source stored as its split 8-bit frame, carries those caps and
        that frame size. `plan` is a CANDIDATE (configure_recording dry-runs one before installing
        it); left out, the installed plan.
        max-bytes uses the RAW frame size for stream-copy too: encoded frames are (much) smaller, so
        the bound is roomy in frames while still hard-capping memory."""
        if plan is None:
            feed_caps, frame_bytes, chroma = self._rec_caps, self._rec_frame_bytes or self._image_size, self._rec_chroma
        else:
            feed_caps, frame_bytes, chroma = self._feed_shape(plan)
        frame_bytes += chroma.size if chroma is not None else 0
        src_caps = self.source.encoded_caps if self._stream_copy else (feed_caps or self._raw_caps)
        # block=true for a FINITE (playback) source -- see _feed_appsrc_props: a batch reprocess must
        # wait for the encoder, not drop. The recorder's appsrc moved from the main pipeline into
        # the session; the rule moved with it (session.push honours `block` before its level check).
        return (f'appsrc name=recsrc is-live=true do-timestamp=false format=time{self._feed_appsrc_props()} '
                f'max-bytes={_REC_QUEUE_FRAMES * frame_bytes} caps="{src_caps}" ! {rec_desc}')

    def activate(self, run_id: str = None) -> dict:
        """Open a recording session (main loop). Refusals are result dicts, never exceptions."""
        if not self.cfg.recording.enabled or not self._session_desc_probe:
            return {"ok": False, "error": "recording disabled by config", "state": self._lifecycle}
        if self._stopping:
            return {"ok": False, "error": "stopping", "state": self._lifecycle}
        if self._session is not None:
            return {"ok": False, "error": "already recording", "state": self._lifecycle}
        if self._closing is not None and self._closing.running:
            # Opening files on that disk would hang this thread, which runs the whole service.
            return {"ok": False, "error": "the previous recording is still being closed; its disk is probably "
                                          "not responding", "state": self._lifecycle}
        self._closing = None
        self._lifecycle = ACTIVATING
        self._session_seq += 1
        try:
            cfg = deepcopy(self.cfg.recording)
            out_dir = cfg.output_dir
            prefix = unique_run_prefix(out_dir, cfg.name_prefix + (f"-{run_id}" if run_id else ""))
            loc = f"{out_dir.rstrip('/')}/{prefix}"
            rec_desc, enc = self._describe_recorder(cfg, loc, self._rec_feed, split=self._split_mode != "off")
            if self._rec_enc is not None and enc != self._rec_enc:
                raise RuntimeError("resolved encoder changed; review recording settings again")
            sess = self._session_factory(self._session_seq, prefix, out_dir, self._session_desc(rec_desc),
                                         header_factory=self._session_header, encoded=self._stream_copy,
                                         on_error=self._on_session_error, on_fragment=self._on_session_fragment)
            sess.run_id, sess.on_format_change = run_id, self._on_session_format_change
            sess.recording_config, sess.recording_encoder = cfg, enc
            # the one per-frame transform of this session: CFA tiling (8-bit Bayer) or the 16-bit split
            sess.recording_tile_mode, sess.recording_tiler = self._tile_mode, self._splitter or self._tiler
            sess.recording_feed, sess.gray16_split_mode = self._rec_feed, self._split_mode
            if self._rec_chroma is not None:
                sess.feed_tail = self._rec_chroma
                sess.feed_luma_bytes = self._rec_frame_bytes or self._image_size
            elif not self._stream_copy:
                sess.feed_layout = self._layout      # (a split frame never needs it: its width is 2 x even)
            sess.settings_path = loc + ".recording-settings.json"
            snapshot = {"schema_version": 1, "created_unix_s": time.time(),
                        "session_index": sess.index, "session_prefix": prefix, "run_id": run_id,
                        "generation": self._settings_generation, "revision": self._settings_revision,
                        "requested": settings.requested(cfg),
                        "resolved": deepcopy((self._settings_view or {}).get("resolved", {"encoder": enc})),
                        "source": {"pixel_format": self.source.pixel_format(),
                                   "width": self._width, "height": self._height, "frame_rate": self._fps}}
            settings.write_snapshot(sess.settings_path, snapshot)
            sess.start(self.drops.summary())
        except Exception as e:   # noqa: BLE001 -- a session that can't open is a refusal, not a crash
            self._lifecycle = INACTIVE
            log.error("recording session %d could not start: %s", self._session_seq, e)
            self._last_result = {"ok": False, "error": f"session start failed: {e}", "state": INACTIVE}
            return self._last_result
        if self.health is not None:
            try:
                sess.health_window = self.health.open_window()
            except Exception as e:   # noqa: BLE001 -- health must never refuse a recording
                log.warning("health window for session %d not opened: %s", sess.index, e)
        self._session = sess
        self._lifecycle = ACTIVE
        # Progress while active: a viewer's "recording for 1m12s - 1 file" only moves if the
        # descriptor is republished between transitions. Files changing is event-driven (the
        # fragment hook); frames/elapsed ride this low-rate tick. Self-cancelling once no session
        # is open, and removed explicitly on deactivate so a quick re-activate can't double it.
        self._progress_timer = GLib.timeout_add_seconds(PROGRESS_INTERVAL_S, self._progress_tick)
        self._last_result = {"ok": True, "state": ACTIVE, "session": sess.describe()}
        return self._last_result

    def deactivate(self, wait_eos: bool = True) -> dict:
        """Finalize the open session (main loop; blocks for at most SESSION_CLOSE_S). The session is
        unpublished BEFORE it starts closing, so the feeders stop seeing it first."""
        sess = self._session
        if sess is None:
            return {"ok": False, "error": "not recording", "state": self._lifecycle}
        self._lifecycle = DEACTIVATING
        self._session = None
        self._stop_progress_timer()
        result = self._close_session_sync(sess, wait_eos)
        self._lifecycle = INACTIVE
        result["state"] = INACTIVE
        self._last_result = result
        return result

    # ---- progress (between transitions) ----------------------------------
    def _stop_progress_timer(self) -> None:
        if self._progress_timer is not None:
            try:
                GLib.source_remove(self._progress_timer)
            except Exception:   # noqa: BLE001 -- already fired its last False
                pass
            self._progress_timer = None

    def _on_session_fragment(self, sess) -> None:
        """A file opened or closed in the OPEN session (main loop, one iteration after the bus)."""
        if self._session is sess:
            self._fire_progress()

    def _progress_tick(self) -> bool:
        if self._session is None:
            self._progress_timer = None
            return False   # nothing open: let the source go
        self._fire_progress()
        return True

    def _fire_progress(self) -> None:
        if self.on_session_progress is None:
            return
        try:
            self.on_session_progress()
        except Exception as e:   # noqa: BLE001 -- a publisher must never touch the recording
            log.warning("session-progress hook failed: %s", e)

    def get_state(self) -> dict:
        """A fresh dict of scalars: safe from any thread (the zenoh adapter reads it off the loop)."""
        sess = self._session
        return {
            "state": self._lifecycle,
            "session": sess.describe() if sess is not None else None,
            "health": {**self.drops.summary(), "stalled": self._stalled,
                       "reconnecting": self._reconnecting},
            "encoder": self._rec_enc,
            "recording_settings": self.recording_settings(),
            "last_result": self._last_result,
        }

    def _close_session_sync(self, sess, wait_eos: bool) -> dict:
        closing = SessionClose(sess)
        closing.begin()
        return self._finish_session_close(closing, wait_eos)

    def _finish_session_close(self, closing: SessionClose, wait_eos: bool) -> dict:
        """The rest of a close that has begun. The EOS is waited for (SESSION_DRAIN_S) when it is worth
        it: a session that already ERRORed may never deliver one."""
        sess = closing.sess
        window = getattr(sess, "health_window", None)
        if window is not None and self.health is not None:
            try:
                sess.health_summary = self.health.close_window(window)
            except Exception as e:   # noqa: BLE001
                log.warning("health summary for session %d lost: %s", sess.index, e)
        info = closing.finish(SESSION_DRAIN_S if wait_eos else 0.0, self.drops.summary())
        if info is None:
            self._closing = closing
            info = {**sess.describe(final=True), "truncated": True}
            info["error"] = info["error"] or (f"the recording did not close within {SESSION_CLOSE_S:.0f}s; its "
                                              "disk is probably not responding")
        where = f"{sess.path_base}-*"
        if info.get("error"):
            log.error("recording session %d closed on an error: %s (%d frame(s), %d segment(s) -> %s)",
                      sess.index, info["error"], info["frames"], info["segments"], where)
        elif info.get("truncated"):
            log.warning("recording session %d finalized LATE: %d frame(s), %d segment(s) -> %s "
                        "(the last segment may be truncated)", sess.index, info["frames"], info["segments"], where)
        else:
            log.info("recording session %d finalized: %d frame(s), %d segment(s) -> %s",
                     sess.index, info["frames"], info["segments"], where)
        out = {"ok": True, "session": info}
        if info.get("error"):
            out["error"] = info["error"]
        return out

    def _on_session_error(self, sess) -> None:
        """A session pipeline posted ERROR (disk full, encoder failure). Runs on the main loop, one
        iteration after the bus dispatch. Ends THAT session; the process keeps serving consumers
        unless session_error_fatal says nobody could ever re-activate it."""
        if self._session is not sess or self._stopping:
            return   # already closed (a deactivate raced the error), or the process is stopping
        log.error("recording session %d failed (%s); closing it", sess.index, sess.error)
        self._recording_ended(self.deactivate(wait_eos=False))

    def _recording_ended(self, result: dict) -> None:
        """Nobody asked for the recording to stop, and it did."""
        if self.on_session_ended is not None:
            try:
                self.on_session_ended(result)
            except Exception as e:   # noqa: BLE001
                log.warning("session-ended hook failed: %s", e)
        if self.session_error_fatal:
            log.error("recorder failed with no control plane to re-activate it; exiting non-zero")
            self._fatal = True
            if self.loop:
                self.loop.quit()

    def _on_session_format_change(self, sess) -> None:
        """The stream-copied camera now sends other parameter sets (a reconfigured or replaced camera, same
        codec and size; main loop). One .mkv track holds one set, so finalize these files and go on in a new
        session. Recording was commanded and stays commanded: to the lifecycle this is a new file."""
        if self._session is not sess or self._stopping:
            return
        log.warning("the camera's encoder parameters changed; closing recording session %d and continuing in "
                    "a new one, from the next keyframe", sess.index)
        self.deactivate(wait_eos=True)
        result = self.activate(run_id=sess.run_id)
        if result["ok"]:
            self._fire_progress()
        else:
            self._recording_ended(result)

    # ---- shutdown ----------------------------------------------------------
    def request_stop(self) -> None:
        """Clean stop: halt acquisition, finalize the open recording session, and inject EOS so the
        main pipeline drains. The bus EOS handler then quits the loop; a timer is the safety net."""
        if self._stopping:
            return
        self._stopping = True
        self.stop_began = time.monotonic()
        self._stop_event.set()   # wake the reconnect backoff, if one is in progress
        log.info("stop requested: stopping acquisition + finalizing the recording")
        # Armed BEFORE the bounded, blocking session drain below, so the worst case is the larger of
        # the two budgets rather than their sum.
        GLib.timeout_add_seconds(5, self._force_quit)
        sess = self._session
        if sess is not None:
            self._session = None
            self._lifecycle = DEACTIVATING
            closing = SessionClose(sess)
            closing.begin()   # recorder EOS first, so its drain overlaps the main pipeline's
        # Replay's reader NULL transition joins its feed callback. Cancel a blocked recorder
        # push before waiting for that callback, while leaving accepted frames queued to drain.
        self._stop_source(closing if sess is not None else self._closing)
        for src in (self.appsrc, self.transport_src, self.unixfd_src):
            if src is not None:
                src.emit("end-of-stream")
        if sess is not None:
            self._last_result = self._finish_session_close(closing, wait_eos=True)
            self._lifecycle = INACTIVE

    def _stop_source(self, closing: Optional[SessionClose]) -> None:
        """Stopping a source joins its feed thread, which may hang in the recorder's disk: `closing` is
        the last session's close, if there was one."""
        self._source_stuck = closing is not None and closing.stuck and closing.running
        if self._source_stuck:
            bounded.run(self.source.stop, _STUCK_SOURCE_S, "stopping the source")
        else:
            self.source.stop()

    def _force_quit(self) -> bool:
        log.warning("EOS did not drain within 5s; forcing stop (recording may be truncated)")
        if self.loop and self.loop.is_running():
            self.loop.quit()
        return False

    def _request_stop_idle(self) -> bool:
        self.request_stop()
        return False   # one-shot idle callback

    @property
    def had_error(self) -> bool:
        """True if the run ended on a pipeline ERROR or a fatal source change (drives the exit code)."""
        return self._fatal

    # ---- run loop ----------------------------------------------------------
    def run(self, on_playing=None) -> None:
        """Start the main pipeline, then capture. `on_playing` runs in between -- pipeline PLAYING, no
        frame delivered yet -- so a boot-active recording session exists before the first frame
        (record-from-frame-one, as always). It returns False to abort: a boot session that cannot
        open is fatal, exactly as an unbuildable recorder always was."""
        bus = self.pipeline.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_bus)

        self.loop = GLib.MainLoop()
        self.pipeline.set_state(Gst.State.PLAYING)
        if on_playing is not None and not on_playing():
            self._fatal = True
            log.error("startup hook failed; shutting down without capturing")
            self.shutdown()
            return
        self._start_source()
        if self.source.reconnect_enabled or self.source.finite:
            GLib.timeout_add_seconds(1, self._watchdog)
        if getattr(self.source, "playback", None) is not None:
            GLib.timeout_add(1000, self._still_tick)   # a held playback keeps its frame on the wire
        GLib.timeout_add_seconds(_HEALTH_INTERVAL_S, self._log_health)
        log.info("running")
        try:
            self.loop.run()
        finally:
            self.shutdown()

    def _start_source(self) -> None:
        # GStreamer live sources detach from capture pools before sharing pixels;
        # replay can retain its decoder buffers. Other sources keep the byte seam.
        start = getattr(self.source, "start_buffers", None)
        if start is not None:
            kwargs = {"shared_memory": self._unixfd_pool}
            if not self.source.finite:
                kwargs["bytes_required"] = lambda: self._tiler is not None or self._splitter is not None
            start(self._on_frame, self._on_encoded, **kwargs)
        else:
            self.source.start(self._on_frame, self._on_encoded)

    def _log_health(self) -> bool:
        """~every _HEALTH_INTERVAL_S: surface drop accounting as a first-class live signal (not just
        at shutdown), and -- first -- whether frames are arriving AT ALL.

        The frame count not MOVING is the signal that matters most, and it was the one thing this
        never said. Every counter below is cumulative, so a pipeline sitting in PLAYING with a dead
        source prints a frozen line that reads exactly like a healthy idle one; the operator only
        finds out when the data turns out to be missing. Assert flow, not existence."""
        if self._stopping:
            return False
        s = self.drops.summary()
        # A playback source that is paused or finished delivers nothing BY DESIGN: idle, not stalled.
        pb = getattr(self.source, "playback", None)
        if pb is not None and pb.state != "playing":
            self._stalled = False
            self._last_health_frames = self._n_pushed
            log.info("health: playback %s (frames=%d)", pb.state, self._n_pushed)
            return True
        # An active reconnect is a KNOWN gap, already logged by the watchdog -- don't double-report.
        if self._n_pushed == self._last_health_frames and not self._reconnecting:
            self._stalled = True
            log.error("health: NO frames in the last %ds (total=%d) -- the pipeline is still PLAYING "
                      "but capture is stalled, not idle", _HEALTH_INTERVAL_S, self._n_pushed)
            return True
        self._stalled = False
        self._last_health_frames = self._n_pushed
        if s["source_gaps"] or s["enqueue_failures"] or s["publish_drops"] or s["pts_rebases"]:
            log.warning("health: frames=%(frames)d source_gaps=%(source_gaps)d "
                        "frames_missing=%(frames_missing)d enqueue_failures=%(enqueue_failures)d "
                        "publish_drops=%(publish_drops)d pts_rebases=%(pts_rebases)d", s)
        else:
            log.info("health: frames=%(frames)d, no drops", s)
        return True

    def _watchdog(self) -> bool:
        """Runs on the main loop ~1 Hz: ask the source whether it's disconnected and, if so,
        kick off a reconnect in its own thread (so backoff doesn't block the pipeline). For a
        finite (playback) source, also notice EOF and finalize cleanly."""
        if self._stopping:
            return False   # remove the watchdog
        if self.source.finite and self.source.finished:
            if self.source.finished_error:
                log.error("playback ended on an error -> finalizing recording, exiting non-zero")
                self._fatal = True   # a truncated reprocess must not look like a complete one
                self.request_stop()
                return False
            if not self.hold_on_finish:
                log.info("playback finished -> finalizing recording and exiting")
                self.request_stop()
                return False
            if not self._held:
                self._held = True
                log.info("playback finished -> finalizing the recording session; holding for a restart")
                if self._session is not None:
                    result = self.deactivate(wait_eos=True)
                    if self.on_playback_finished is not None:
                        try:
                            self.on_playback_finished(result)
                        except Exception as e:   # noqa: BLE001
                            log.warning("playback-finished hook failed: %s", e)
            return True
        self._held = False   # a restart from the end: the next end finalizes again
        if self._reconnecting:
            return True
        if not self.source.reconnect_enabled:
            return True    # finite-only watchdog: nothing to reconnect
        if self.source.is_disconnected():
            log.warning("source reports disconnect -> reconnecting")
            self._reconnecting = True
            self._reconnect_thread = threading.Thread(target=self._reconnect, name="reconnect",
                                                      daemon=True)
            self._reconnect_thread.start()
        return True

    def _reconnect(self) -> None:
        """Thread target. The loop is separate so `_reconnecting` is released NO MATTER HOW it ends.

        That flag is what the watchdog gates on (`if self._reconnecting: return True`), so losing it
        is not a degraded state, it is a terminal one: no further reconnect is ever attempted, the
        pipeline sits in PLAYING with a dead source, the recording is never finalized, and the health
        line goes on printing frozen counters that read as healthy. A `finally` is the only way to
        make that invariant hold against a raise nobody predicted."""
        try:
            self._reconnect_loop()
        finally:
            self._reconnecting = False

    def _reconnect_loop(self) -> None:
        """Backoff loop (own thread): re-open the source until it returns, then re-arm the
        feeder. The GStreamer pipeline stays PLAYING throughout -- the appsrc just idles, so
        the recording isn't finalized and consumers keep their shm connection."""
        self.source.stop()   # best-effort: drop the dead acquisition
        backoff = self.cfg.camera.reconnect_backoff_s
        attempt = 0
        while not self._stopping:
            attempt += 1
            try:
                self.source.reopen()
                if self._stopping:
                    # A stop landed INSIDE the reopen window, which is multi-second by construction
                    # (open + configure + up to ptp_lock_timeout_s waiting for PTP). Re-arming here
                    # would take a FRESH device control privilege after shutdown() already released
                    # it, and this daemon thread would then die at interpreter exit still holding it
                    # -- exactly the non-deterministic GigE release #41 removed. Hand it straight back.
                    log.info("stop requested during reopen; releasing the reacquired source")
                    try:
                        self.source.stop()
                        self.source.close()
                    except Exception as e:   # noqa: BLE001 -- teardown must finish regardless
                        log.warning("releasing the source after an aborted reconnect: %s", e)
                    return
                # The reopened source restarts its own timeline, so drop both pieces of per-frame
                # state that are keyed to the OLD one:
                #  - the publish-rate window, or a backward step across the reconnect holds the
                #    plugin endpoint shut for the rest of the run (_should_publish);
                #  - the PTS memo, because a rebuilt GigE stream restarts the GVSP block id at 1. A
                #    flap inside the memo's ~256-frame window would then HIT on a recycled frame_id
                #    and return that OLD frame's pts -- and the memo hit returns BEFORE the
                #    monotonicity guard, so a backward PTS would go straight into the muxer.
                #    (usb/rtsp are immune: gstbase's frame_id is a host counter that deliberately
                #    survives reopen for drop accounting.)
                self._last_pub_ts = None
                self._pub_seq = 0
                with self._base_lock:
                    self._pts_memo.clear()
                sess = self._session
                if sess is not None:
                    sess.resync()   # a stream-copied recording resumes on a keyframe
                # start() is INSIDE the try deliberately. For GigE it issues Aravis CONTROL writes
                # (set_acquisition_mode, start_acquisition) which raise GLib.Error if the camera
                # drops again between reopen and AcquisitionStart -- an ordinary sequence while a
                # camera reboots: the link comes up, reopen() succeeds, it drops before acquisition
                # starts. Left outside, that exception escaped the thread with `_reconnecting` stuck
                # True and the watchdog gated shut, so capture stopped PERMANENTLY and silently. In
                # here it is just a failed attempt: log it, back off, try again.
                self._start_source()
            except SourceConfigChanged as e:
                # The stream came back DIFFERENT (codec/geometry). The appsrc caps are fixed at
                # build(), so no in-process reopen can carry on: finalize the recording cleanly and
                # exit non-zero; the supervisor/compose restart re-probes and rebuilds for the new
                # format.
                log.error("%s -- finalizing recording and exiting for a clean rebuild", e)
                self._fatal = True
                GLib.idle_add(self._request_stop_idle)
                return
            except Exception as e:   # noqa: BLE001 - never let the reconnect thread die
                log.warning("reconnect attempt %d failed: %s (retry in %.1fs)", attempt, e, backoff)
                if self._stop_event.wait(backoff):
                    return           # stop requested mid-backoff
                backoff = min(backoff * 2, self.cfg.camera.reconnect_backoff_max_s)
                continue
            log.info("source reconnected after %d attempt(s); resuming capture", attempt)
            return

    def _on_bus(self, _bus, msg) -> None:
        if msg.type == Gst.MessageType.ERROR:
            err, dbg = msg.parse_error()
            log.error("GStreamer ERROR: %s | %s", err, dbg)
            self._fatal = True   # surfaced as a non-zero exit (disk full etc. must not look clean)
            if self.loop:
                self.loop.quit()
        elif msg.type == Gst.MessageType.EOS:
            log.info("EOS")
            if self.loop:
                self.loop.quit()

    def _join_reconnect(self) -> None:
        """Wait for an in-flight reconnect before releasing the device. Without this the worker is
        unowned: it can finish a reopen() AFTER close() ran, re-acquiring the camera, and then die at
        interpreter exit still holding the control privilege -- which the camera keeps reserved until
        its heartbeat timeout expires. _stop_event has already been set, so the backoff wait returns
        immediately AND the PTP lock wait inside a reopen bails out (it polls the same event via
        source.stop_event); the remaining wait is the non-waiting tail of one reopen -- Aravis
        control I/O. Best-effort: we log rather than block shutdown indefinitely."""
        t = self._reconnect_thread
        if t is None or not t.is_alive():
            return
        log.info("waiting up to %.0fs for the in-flight reconnect to finish", _RECONNECT_JOIN_S)
        t.join(timeout=_RECONNECT_JOIN_S)
        if t.is_alive():
            log.warning("reconnect thread still running after %.0fs; the device may be released late "
                        "(a GigE camera can hold its control privilege until the heartbeat timeout)",
                        _RECONNECT_JOIN_S)

    def shutdown(self) -> None:
        log.info("shutting down (pushed %d frames)", self._n_pushed)
        stop_source = not self._stopping   # error/EOS path that didn't go through request_stop
        if stop_source:
            self.stop_began = time.monotonic()
        self._stopping = True
        self._stop_event.set()   # wake a reconnect backoff so the worker can exit and be joined
        if self.health is not None:
            # Join the health thread (bounded) BEFORE the source is released: a device read in flight
            # holds a reference that would delay the GigE control-privilege release. Also removes
            # the snapshot file -- a stopped service must not read as current.
            self.health.stop()
        sess = self._session
        if sess is not None:
            # Only reachable when the MAIN pipeline errored (its bus handler quits the loop without
            # request_stop): a transport-sink failure must not truncate a healthy recording.
            self._session = None
            closing = SessionClose(sess)
            closing.begin()   # wake a blocked replay push before source.stop joins the feeder
        if stop_source:
            self._stop_source(closing if sess is not None else self._closing)
        if sess is not None:
            self._last_result = self._finish_session_close(closing, wait_eos=True)
            self._lifecycle = INACTIVE
        if self.pipeline:
            bounded.run(lambda: self.pipeline.set_state(Gst.State.NULL), _PIPELINE_NULL_S,
                        "stopping the main pipeline")
        self._join_reconnect()   # must precede close(): a late reopen would re-take the device
        try:
            # surrender the device (GigE: control privilege) deterministically
            if self._source_stuck:
                bounded.run(self.source.close, _STUCK_SOURCE_S, "closing the source")
            else:
                self.source.close()
        except Exception as e:    # noqa: BLE001 -- shutdown must finish regardless
            log.warning("source close: %s", e)
        s = self.drops.summary()
        log.info("drop summary: frames=%(frames)d source_gaps=%(source_gaps)d "
                 "frames_missing=%(frames_missing)d enqueue_failures=%(enqueue_failures)d "
                 "publish_drops=%(publish_drops)d pts_rebases=%(pts_rebases)d", s)
