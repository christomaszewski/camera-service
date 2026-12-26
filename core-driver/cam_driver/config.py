"""Configuration model loaded from YAML.

A key the schema does not know is logged and ignored, so the file can carry knobs for a newer
version. One that is a character or two away from a known key is an error: that is a typo, and the
setting it was meant for would silently keep its default. `null` means "not set": the default.

Schema (symmetric across source types):
  camera:   GENERAL settings + `type` (gige|usb|rtsp|replay|pcap) -> selects the source frontend.
  gige:/usb:/rtsp:/replay:/pcap:   the SELECTED source's specifics.
The `camera.frame_rate` + reconnect knobs are general; parse_config overlays them onto the active
source's effective config, so the source code reads them from its own block while the YAML sets them
ONCE under `camera:`.

One file, two consumers: the `camera`/`<source>`/`recording`/`preview`/`transport`/`control` sections
drive the core pipeline; the `plugins` list is for the per-sensor supervisor / cam-up (spawns each enabled plugin).
"""
from __future__ import annotations

import functools
import logging
import os
import re
import time
import typing
from dataclasses import dataclass, field, fields, replace
from typing import Optional

log = logging.getLogger(__name__)


@dataclass
class ROI:
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0


@dataclass
class CameraConfig:
    """GENERAL camera settings, shared by every source. `type` selects the source frontend; per-source
    specifics live in the matching gige:/usb:/rtsp: block. frame_rate + the reconnect knobs are general
    -- parse_config overlays them onto the active source's config (the source reads them from its own
    block; the YAML sets them once here)."""
    type: str = "gige"                       # gige (GVSP/Aravis) | usb (v4l2) | rtsp |
    #                                          replay (recorded run) | pcap (usbmon capture)
    frame_rate: Optional[float] = None       # target/delivered fps: gige requests it, usb pins it, rtsp informational
    # Reconnect/backoff: recover from a source dropping/stalling without dying or corrupting the recording
    # -- the pipeline stays up while a watchdog re-opens the source (gige: control-lost/no-buffer; usb:
    # unplug/stall; rtsp: stalled stream).
    reconnect: bool = True
    reconnect_timeout_s: float = 5.0         # no data for this long => disconnected -> reopen
    reconnect_backoff_s: float = 1.0         # initial delay between re-open attempts
    reconnect_backoff_max_s: float = 30.0    # exponential backoff cap


@dataclass
class GigeConfig:
    """GVSP/Aravis source params (camera.type == gige)."""
    camera_id: Optional[str] = None          # serial / name; None = first device found
    fake: bool = False                        # use Aravis in-process "Fake" camera (no hardware/network)
    pixel_format: Optional[str] = "Mono8"
    roi: Optional[ROI] = None
    packet_size: int = 9000
    packet_delay: Optional[int] = None
    n_stream_buffers: int = 20

    timestamp_source: str = "ptp_chunk"       # ptp_chunk | camera | system
    ptp_enable: bool = True
    ptp_mode: str = "SlaveOnly"
    ptp_lock_timeout_s: float = 10.0
    chunk_selectors: str = "Timestamp,FrameID"
    chunk_timestamp_name: str = "ChunkTimestamp"
    chunk_frame_id_name: str = "ChunkFrameID"

    # General settings -- set in the `camera:` block; parse_config overlays them here (NOT per-source YAML).
    frame_rate: Optional[float] = None
    reconnect: bool = True
    reconnect_timeout_s: float = 5.0


@dataclass
class UsbConfig:
    """USB / v4l2 source params (camera.type == usb)."""
    device: str = "/dev/video0"       # prefer a stable /dev/v4l/by-id/... path on real hardware
    fake: bool = False                # videotestsrc instead of v4l2src (CI/dev; no device needed)
    pixel_format: str = "GRAY8"       # delivered format: raw (GRAY8/YUY2/I420/...) or encoded (MJPEG/H264/H265)
    width: int = 640
    height: int = 480
    sof_timestamps: bool = False      # use the v4l2 DRIVER per-frame timestamp (do-timestamp=false ->
    #   'sof' provenance) instead of host arrival. OPT-IN: the gain is camera-dependent -- a cam that
    #   timestamps at start-of-exposure wins; many cheap UVC cams timestamp at dequeue (== arrival, no
    #   gain) or report zeros (we sanity-check and fall back to arrival). Ignored for fake sources.
    # The camera's own COMMAND channel, beside the video: the protocol it speaks + its device node.
    # flir-boson = FLIR's serial command protocol on the Boson's USB CDC-ACM port (use the stable
    # /dev/serial/by-id/usb-FLIR_Boson_<sn>-if00 path). Drives the `boson` health provider
    # (docs/HEALTH.md); cam-up maps the device into the core container. FLAT keys on purpose: cam-up's
    # stdlib YAML fallback reads source blocks as flat scalars, and a nested `device:` would clobber
    # usb.device.
    control_protocol: str = ""        # "" = none | flir-boson
    control_device: str = ""

    # General settings -- set in the `camera:` block; parse_config overlays them here (NOT per-source YAML).
    frame_rate: float = 30.0
    reconnect: bool = True            # hotplug/stall recovery: a data-starvation watchdog reopens the v4l2
    #   device when frames stop (unplug, stall, or absent at startup). Use a STABLE /dev/v4l/by-id/... path.
    reconnect_timeout_s: float = 5.0


@dataclass
class RtspConfig:
    """RTSP source params (camera.type == rtsp). Always encoded -> stream-copy recording + decode for
    consumers, with RTCP->NTP per-frame provenance on gst>=1.24."""
    url: str = "rtsp://127.0.0.1:8554/test"
    user: str = ""                    # login, if the camera wants one. rtsp://user:password@host/... works
    password: str = field(default="", repr=False)   # too; either way it stays out of the log
    probe: bool = True                # `rtspsrc ! parsebin` probe at open() for codec+geometry (the source
    #                                   of truth). codec/width/height below are FALLBACKS (probe fail/off).
    codec: str = "h264"               # h264 | h265 | mjpeg (fallback; the probe overrides)
    latency_ms: int = 200             # rtspsrc jitter-buffer latency
    width: int = 640                  # fallback (the probe overrides)
    height: int = 480                 # fallback (the probe overrides)
    protocols: str = ""               # rtspsrc transport: "" = default (udp w/ tcp fallback),
    #                                   "tcp" forces RTP-over-TCP (firewalls / Docker NAT / lossy nets)
    decoder: str = "auto"             # consumer decode branch: auto = HW (NVDEC) when present, changing to
    #                                   software after 25 s of video without a picture |
    #                                   software = avdec from the start, for streams HW decode can't start
    #                                   on (no-IDR/intra-refresh cameras; see formats.select_decoder)
    timestamps: str = "auto"          # auto = arrival time, then the camera's clock (RTCP) once it has passed
    #                                   a check (~10 s) and is within 1 s of the host's | ntp = the camera's
    #                                   clock, unchecked | arrival

    # General settings -- set in the `camera:` block; parse_config overlays them here (NOT per-source YAML).
    frame_rate: float = 30.0          # informational; the stream sets the real rate
    reconnect: bool = True            # auto-recover a stalled stream (camera ACKs PLAY then streams no media)
    reconnect_timeout_s: float = 5.0


SHM_FRAMINGS = ("raw", "header", "unixfd")
RTSP_TIMESTAMPS = ("auto", "ntp", "arrival")
CONTROL_PROTOCOLS = ("flir-boson",)   # usb.control_protocol


@dataclass
class ShmConfig:
    """Same-host shared-memory INPUT (camera.type == shm): frames from another process's GStreamer
    `shmsink` -- ANY pipeline's raw video (framing: raw -- a simulator's render, a point-cloud
    preview, another instance's raw endpoint), or the service's own header transport
    (framing: header, `application/x-cam-frame`) from a writer that owns real per-frame timestamps.
    The WRITER owns the socket; the core is the client and rides its restarts (docs/TRANSPORT.md)."""
    socket_path: str = "/tmp/cam/in"   # in the instance's socket volume; the writer runs with ipc: host
    framing: str = "raw"               # raw = video/x-raw, caps pinned below | header = self-stamped |
    #                                    unixfd = native caps over the writer's unixfdsink (GStreamer >= 1.24
    #                                    on BOTH sides: JP7); frame id / capture ns ride buffer.offset /
    #                                    offset_end like the core's own unixfd output, else arrival stamps
    pixel_format: str = "RGB"          # GStreamer raw format (or Aravis-style Mono8/BayerRG8). PINNED:
    #                                    shm carries bytes only, so raw frames take these caps; header
    #                                    frames are CHECKED against them (a mismatch is a legible stop)
    width: int = 640
    height: int = 480

    # General settings overlay slot (set under `camera:`); parse_config overlays them here.
    frame_rate: float = 10.0           # the caps' framerate (raw); informational for header frames
    reconnect: bool = True             # the writer comes and goes: reopen on data starvation / bus error
    reconnect_timeout_s: float = 5.0


@dataclass
class ReplayConfig:
    """Recorded-run playback source (camera.type == replay): re-run the service against a run
    THIS service previously recorded (<prefix>-NNNNN.mkv parts + <prefix>.csv/.json sidecar).
    Frames are re-delivered with their sidecar-recorded per-frame stamps (provenance intact),
    so plugins/recording downstream behave as if the original camera were live."""
    path: str = ""                # a run directory (EVERY session inside plays, in timeline order),
    #                               or one session's prefix path (<dir>/<prefix>-<stamp>)
    run: str = ""                 # pin one session's prefix when `path` is a dir holding several
    sessions: Optional[list] = None  # exact selected prefixes; mutually exclusive with run
    proxy: Optional[dict] = None     # Rig's resolved artifact identity, for diagnostics/provenance
    # The silence between two sessions is the recorded gap -- capped here so a directory that
    # accumulated runs over days does not wait days between them. 0 = verbatim. Forced verbatim
    # when playback.epoch_unix_ns places the replay on a shared timeline (a collapsed gap would
    # put every later session in the wrong place against the bag).
    gap_max_s: float = 5.0
    speed: float = 1.0            # pacing: 1.0 = realtime by sidecar timestamps, 2.0 = 2x,
    #                               0 = as fast as the pipeline drains (tests / batch reprocess)
    loop: bool = False            # restart at EOF, shifting timestamps to stay monotonic
    retime: str = "original"      # original = faithful historical stamps | wall = rebase the run
    #                               onto NOW at start (live consumers see fresh timestamps)
    decoder: str = "auto"         # consumer decode branch for stream-copy runs: auto | software

    # General settings overlay slot (set under `camera:`); replay derives its real rate from the
    # sidecar, so frame_rate here only overrides the derived value when explicitly set.
    frame_rate: Optional[float] = None


@dataclass
class PcapConfig:
    """usbmon-capture playback source (camera.type == pcap): replay a Wireshark-on-Linux pcap/
    pcapng of a USB (UVC) camera -- e.g. a 16-bit thermal core (uncompressed Y16 -> GRAY16_LE)
    or an MJPEG webcam. pixel_format/width/height are pinned here exactly like a real UVC cam;
    the reassembled frames are validated against them (mismatch = a legible startup error)."""
    path: str = ""                    # the .pcap/.pcapng file
    pixel_format: str = "GRAY16_LE"   # raw (GRAY16_LE/GRAY8/YUY2/...) or MJPEG
    width: int = 640
    height: int = 512
    # usbmon stream pin; None = auto-detect the busiest UVC-looking IN endpoint. Partial pins
    # (e.g. just device:) constrain the auto-detection.
    bus: Optional[int] = None
    device: Optional[int] = None
    endpoint: Optional[int] = None
    speed: float = 1.0                # pacing by capture timestamps (see ReplayConfig.speed)
    loop: bool = False
    retime: str = "original"          # original | wall (see ReplayConfig.retime)

    # General settings overlay slot; the capture's own timing sets the real rate.
    frame_rate: Optional[float] = None


@dataclass
class RecordingConfig:
    enabled: bool = True
    encoder: str = "auto"
    # Opt-in lossy H.264 (encoder: x264), 8-bit input only. Higher CRF = smaller/lower quality.
    # Keep presets explicit: ultrafast minimizes CPU; slower presets spend CPU to shrink files.
    x264_crf: int = 23                 # 1..50 (0/lossless is outside this 4:2:0 recording mode)
    x264_preset: str = "ultrafast"
    # Where recordings land, by SHAPE (resolve_recording_dir; no magic values):
    #   "" (default) -> the managed layout: <data root>[/runs/<id>]/recordings/<instance>
    #   relative     -> a subdir under that managed recordings root, REPLACING <instance>
    #   absolute     -> a verbatim pin (no data-root rooting, no run registry, no instance subdir)
    output_dir: str = ""
    name_prefix: str = "cam"
    segment_seconds: int = 60
    bayer_pattern: Optional[str] = None
    # Pre-encode CFA tiling: deinterleave an 8-bit Bayer mosaic into 4 quadrant sub-planes so the lossless
    # codec's spatial + temporal prediction stops fighting the CFA checkerboard. Recorder-only
    # (transport/preview/raw still see the mosaic); playback must untile (mode is flagged in the sidecar).
    #   off | plain (== true) | green_diff | rct
    # plain = quadrant tiling (the big win); green_diff = + (Gb-Gr) residual (safe, near-free); rct = +
    # a reversible R-G/B-G/Gb-Gr colour transform (higher ceiling, but the 8-bit wrap taxes a predictive
    # HW codec -- measure it). See cam_driver.bayer_tile. A plain `true`/`false` still works.
    bayer_tile: str = "off"
    # Temporal-compression window: the I-frame ("keyframe") interval in SECONDS -> the longest span the
    # encoder can predict across. Bigger = smaller files but coarser seek + less corruption resilience.
    # 0 = leave the encoder default. For archival lossless, set this to your segment length (or a few
    # seconds for a seek/size balance). Ignored by ffv1 (intra-only). Maps to iframeinterval / x265 keyint.
    keyframe_interval_s: float = 0.0
    # B-frames between reference frames (0 = P-only / lowest latency; more = better compression). HW
    # lossless B-frame support is encoder/firmware-dependent (on the Orin nvv4l2enc it's Xavier-only =
    # a no-op). Ignored by ffv1.
    bframes: int = 0
    # NVENC (hw-hevc-lossless) tuning. preset-level controls how hard the HW encoder searches for a
    # compact LOSSLESS representation: bigger = smaller files but slower encode -- watch real-time, a
    # 5MP@fps recorder must keep up or it drops frames. "" leaves the encoder default (UltraFast = the
    # FASTEST + LARGEST). Accepts ultrafast(1)|fast(2)|medium(3)|slow(4) or the number.
    nvenc_preset: str = ""
    nvenc_maxperf: bool = True   # maxperf-enable (deprecated; high GPU clocks for throughput)
    # How an 8-bit mono/Bayer frame reaches the hardware lossless encoder (recorder.LUMA_FEEDS):
    #   auto         NV12 built by the feeder (the frame + shared constant chroma; the VIC makes the NV24
    #                the encoder needs) once a start-up probe has proven it bit-exact on this host at this
    #                geometry -- about half the recorder's CPU. Otherwise the videoconvert feed.
    #   nv12         the same without the probe
    #   videoconvert GRAY8 -> videoconvert -> NV24, the feed of every earlier release
    nvenc_feed: str = "auto"
    # Store a 16-bit mono/Bayer source through the 8-bit lossless recorder: each sample split into its
    # two bytes, side by side in one 8-bit frame twice as wide (cam_driver.gray16_split). On a Jetson
    # that moves a 16-bit recording from FFV1 on the CPU (three cores for 640x512 at 60 fps) to the
    # hardware encoder at about a seventh of the CPU, for a file a few points larger. Recorder-only:
    # transport and preview keep the 16-bit frame, and the sidecar's gray16_split_mode has replay and
    # export join it again -- which needs a build that knows the field, so it is opt-in.
    #   off | fold
    # Used with the hardware encoder behind a feed proven bit-exact at the split geometry (NV12, else
    # videoconvert: see nvenc_feed), or with an explicit encoder: x265-lossless; otherwise the 16-bit
    # frame is recorded as before.
    gray16_split: str = "off"
    # Threads for the conversion in front of the encoder (x264, x265, ffv1, colour): spreads it over
    # cores so the recorder keeps real time. 0 = all cores. The copy of a mono/Bayer plane into the
    # HARDWARE lossless encoder's full-range NV24 always uses one, whatever this says: more threads
    # only cost CPU there (measured on an Orin; recorder.convert_threads).
    videoconvert_threads: int = 4


@dataclass
class PreviewConfig:
    enabled: bool = False
    sink: str = "fakesink sync=false"


@dataclass
class TransportEndpoint:
    enabled: bool = False
    socket_path: str = ""
    shm_size: int = 0             # bytes for the shm area; 0 = auto (frame_size * 8)
    max_rate_hz: float = 0.0      # publish-rate cap (plugin endpoint); 0 = every frame. With a known source
    #                               rate this is every-Nth-frame decimation, N = ceil(fps / cap) -- never
    #                               exceeds the cap, evenly spaced; pick a cap that divides the source rate


@dataclass
class TransportConfig:
    # `application/x-cam-frame` endpoint (36-byte header + frame) for out-of-process plugins:
    plugin_endpoint: TransportEndpoint = field(
        default_factory=lambda: TransportEndpoint(enabled=True, socket_path="/tmp/cam/frames"))
    # optional clean `video/x-raw` endpoint for generic same-host tools (no metadata):
    raw_endpoint: TransportEndpoint = field(
        default_factory=lambda: TransportEndpoint(enabled=False, socket_path="/tmp/cam/raw"))


@dataclass
class PluginConfig:
    name: str
    enabled: bool = True
    command: Optional[list] = None    # explicit launch command (list of args); else resolved by name
    restart: bool = True              # restart this plugin if it exits unexpectedly
    # "process" = lightweight, spawned in-image by the supervisor; "container" = a heavy
    # plugin with its own image, run as a compose sibling (the launcher maps it to a profile).
    isolation: str = "process"
    params: dict = field(default_factory=dict)   # plugin-specific (e.g. ROS params); consumed by the supervisor


LIFECYCLE_STATES = ("active", "inactive")
PLAYBACK_STATES = ("playing", "paused")
PLAYBACK_ON_FINISH = ("auto", "hold", "exit")


@dataclass
class PlaybackConfig:
    """Runtime playback policy shared by the playback sources (camera.type == replay | pcap): how
    playback STARTS, where its timeline ZERO is, and what happens at the END (docs/PLAYBACK.md).
    The per-source blocks (replay:/pcap:) keep what is about the DATA -- path, speed, loop, retime;
    this block is about the run an orchestrator composes several producers into."""
    initial_state: str = "playing"    # playing | paused (hold the first frame until `resume` or the gate below)
    # Release gate: resume itself at this wall instant. rig hands every producer of a replay the same
    # one, so N cameras and a bag player start together instead of at their own container start.
    start_at_unix_s: Optional[float] = None
    # Timeline zero shared with sibling producers (the bag's start): frame k is released
    # (ts_k - epoch - from_s * 1e9)/speed after playback starts (from_s defaults to 0), WHEREVER
    # the first recorded frame sits -- preserving its place relative to the bag. None = the
    # data's own first stamp (playback starts on frame 0, the pre-epoch behaviour). Frames before
    # the epoch are skipped (they are before the shared zero).
    epoch_unix_ns: Optional[int] = None
    from_s: Optional[float] = None    # window: skip before epoch + from_s; pace from this boundary
    to_s: Optional[float] = None      # window: finish at epoch + to_s (exclusive)
    # At end-of-data: hold = stay up, keys served, `restart` accepted (an orchestrated run, where a
    # 0-exit under compose `restart: unless-stopped` would just start over) | exit = finalize + exit 0
    # (the bare `python3 main.py` tool) | auto = hold iff the control plane is enabled, i.e. iff
    # something could ever restart it.
    on_finish: str = "auto"


@dataclass
class ControlConfig:
    """Lifecycle control: the state the core BOOTS into, how a restart remembers it, and the zenoh
    control plane that switches it at runtime (docs/LIFECYCLE.md). The camera streams to consumers in
    EITHER state; what a transition switches is the high-fidelity recorder (a recording SESSION with
    its own prefix + sidecar). SIGUSR1 (activate) / SIGUSR2 (deactivate) on the core process always
    work too, control plane or not."""
    # active   = record from the first frame -- today's behaviour, and the default so every existing
    #            config is unchanged. inactive = stream only; the recorder waits for an activate.
    #            A `recording.enabled: false` config boots inactive regardless (nothing can activate it).
    initial_state: str = "active"
    # A CRASH restart resumes the last commanded state (kept in a file in the socket volume, which
    # outlives the container); a graceful stop forgets it, so `down`/`up` boots from initial_state.
    resume_state: bool = True
    state_file: str = ""      # default: <dir of transport.plugin_endpoint.socket_path>/lifecycle.state
    # The zenoh control plane: presence + state + change_state at fleet/<VEHICLE_ID>/svc/<CAM_INSTANCE>/
    # lifecycle. Best-effort -- a missing binding or an unreachable router never stops capture.
    enabled: bool = True
    # Zenoh endpoints to connect to, comma-separated; "" = multicast scouting only. None (unset) defers
    # to the ZENOH_CONNECT env, then tcp/localhost:7447 (the vehicle's rmw_zenohd). A stock zenohd /
    # zenoh-bridge-remote-api on the same segment is also found by scouting, router or not.
    zenoh_connect: Optional[str] = None


HEALTH_PROVIDERS = ("genicam", "boson")
HEALTH_AUTO = ("auto", True, False)


@dataclass
class HealthConfig:
    """Service health (docs/HEALTH.md): one snapshot shaped like ROS 2 diagnostic_msgs/DiagnosticArray
    -- `stream` + `recording` from the pipeline's own counters (every config), `camera` from a device
    provider when one applies -- published at fleet/<VEHICLE_ID>/svc/<CAM_INSTANCE>/health on the
    control plane's zenoh session, written to a JSON file on the socket volume, and summarized into
    each recording session's JSON. Observational only: nothing here ever stops capture."""
    enabled: bool = True
    interval_s: float = 1.0
    # A provider that keeps failing holds its last good values this long, then its components go STALE.
    stale_after_s: float = 5.0
    # No frame for this long (or 3 frame intervals, whichever is longer) -> `stream` is ERROR.
    stall_after_s: float = 5.0
    write_file: bool = True
    file: str = ""            # default: <dir of transport.plugin_endpoint.socket_path>/health.json
    # Per-provider settings, keyed by provider name. genicam: {enabled: auto|true|false,
    # features: {<value name>: <GenICam feature>}} -- auto = on for a GenICam-backed source (gige).
    # boson: {enabled: auto|true|false} -- auto = on when usb.control_protocol is flir-boson.
    providers: dict = field(default_factory=dict)
    # Thresholds by value name: {temp.sensor_c: {warn_above: 65, error_above: 75}}. Keys:
    # warn_above / error_above / warn_below / error_below. Overlays the built-in disk.free_pct rule.
    limits: dict = field(default_factory=dict)


@dataclass
class AppConfig:
    camera: CameraConfig = field(default_factory=CameraConfig)   # GENERAL settings + source `type`
    gige: GigeConfig = field(default_factory=GigeConfig)         # gige source params
    usb: UsbConfig = field(default_factory=UsbConfig)            # usb source params
    rtsp: RtspConfig = field(default_factory=RtspConfig)         # rtsp source params
    shm: ShmConfig = field(default_factory=ShmConfig)            # shared-memory INPUT params
    replay: ReplayConfig = field(default_factory=ReplayConfig)   # recorded-run playback params
    pcap: PcapConfig = field(default_factory=PcapConfig)         # usbmon-capture playback params
    recording: RecordingConfig = field(default_factory=RecordingConfig)
    preview: PreviewConfig = field(default_factory=PreviewConfig)
    transport: TransportConfig = field(default_factory=TransportConfig)
    control: ControlConfig = field(default_factory=ControlConfig)
    health: HealthConfig = field(default_factory=HealthConfig)
    playback: PlaybackConfig = field(default_factory=PlaybackConfig)   # start / timeline / end policy
    plugins: list = field(default_factory=list)   # list[PluginConfig], for the plugin supervisor


@functools.lru_cache(maxsize=None)
def _hints(cls):
    """Resolve a dataclass's (PEP 563 string) annotations to real types, once per class."""
    return typing.get_type_hints(cls)


def _numeric_kind(hint):
    """Return int/float if `hint` is that numeric type (incl. Optional[...]), else None.
    bool is intentionally NOT numeric here: it subclasses int, so int(True)==1 would otherwise
    coerce a stray boolean silently."""
    args = typing.get_args(hint)
    if args:                                   # Optional[X] == Union[X, None]
        non_none = [a for a in args if a is not type(None)]
        hint = non_none[0] if len(non_none) == 1 else None
    return hint if hint in (int, float) else None


_TRUE, _FALSE = ("true", "yes", "on", "1"), ("false", "no", "off", "0")
_FILE_KEYS = ("name", "service")      # top-level keys for cam-up and rig, not for the core


def parse_bool(value, where: str) -> bool:
    """A YAML boolean, or the same words in quotes. bool("false") is True, which switched things on."""
    word = str(value).strip().lower()
    if word in _TRUE or word in _FALSE:
        return word in _TRUE
    raise ValueError(f"{where}: expected true or false, got {value!r}")


def _typo_of(key: str, known) -> Optional[str]:
    """The known name `key` was probably meant to be: one edit away, or two for a long name (a swap of
    neighbouring letters counts as one). None when nothing is that close."""
    def distance(a, b):
        before, last = [], list(range(len(b) + 1))
        for i, x in enumerate(a, 1):
            row = [i]
            for j, y in enumerate(b, 1):
                row.append(min(last[j] + 1, row[j - 1] + 1, last[j - 1] + (x != y)))
                if i > 1 and j > 1 and x == b[j - 2] and a[i - 2] == y:
                    row[j] = min(row[j], before[j - 2] + 1)
            before, last = last, row
        return last[-1]
    key = key.lower().replace("-", "_")
    best = min(known, key=lambda name: distance(key, name))
    return best if distance(key, best) <= (2 if len(best) >= 8 else 1) else None


def _check_keys(data, known, where: str) -> None:
    prefix = where + "." if where else ""
    for key in data:
        if key in known:
            continue
        meant = _typo_of(str(key), known)
        if meant is not None:
            raise ValueError(f"{prefix}{key}: unknown setting; did you mean {meant!r}?")
        log.warning("config: %s%s is not a setting of this version; ignored", prefix, key)


def _section(data, where: str) -> dict:
    if data is None:
        return {}
    if not isinstance(data, dict):
        # not the value: `rtsp: rtsp://user:password@...` would put the password in the log
        raise ValueError(f"{where}: expected a map of settings, got {type(data).__name__}")
    return data


def _known_values(cls, data, where: str) -> dict:
    """The settings of `data` that `cls` has, type-checked. A null leaves the default in place, except
    where the field is Optional and None is a value of its own."""
    hints, known = _hints(cls), {f.name for f in fields(cls)}
    _check_keys(data, known, where)
    out = {}
    for key, value in data.items():
        if key not in known or (value is None and type(None) not in typing.get_args(hints[key])):
            continue
        out[key] = parse_bool(value, f"{where}.{key}") if hints[key] is bool else _coerce(cls, key, value)
    return out


def _coerce(cls, key, value):
    """Coerce `value` to field `key`'s annotated numeric type, with a clear, field-named error.
    Non-numeric fields (and None) pass through untouched. This turns a YAML typo like
    `height: 1080p` into a fast, legible `UsbConfig.height: expected int, got '1080p'` at parse
    time -- instead of a cryptic int() crash deep in a source that then looks like a downstream
    transport/bridge failure (the bug that motivated this)."""
    kind = _numeric_kind(_hints(cls).get(key))
    if kind is None or value is None:
        return value
    if isinstance(value, bool):                # see _numeric_kind: bool is not a valid numeric here
        raise ValueError(f"{cls.__name__}.{key}: expected {kind.__name__}, got bool {value!r}")
    try:
        return kind(value)
    except (TypeError, ValueError):
        raise ValueError(f"{cls.__name__}.{key}: expected {kind.__name__}, got {value!r}") from None


def _build(cls, data, where: str):
    """Instantiate a dataclass from the config section called `where`."""
    return cls(**_known_values(cls, _section(data, where), where))


def _merge_endpoint(data, default: TransportEndpoint, where: str) -> TransportEndpoint:
    """Overlay provided keys onto a default endpoint (keeps default enabled/socket_path)."""
    return replace(default, **_known_values(TransportEndpoint, _section(data, where), where))


def parse_config(raw: dict) -> AppConfig:
    """Build the config from an already-parsed dict (no YAML dependency; unit-testable)."""
    raw = _section(raw, "the config file")
    _check_keys(raw, {f.name for f in fields(AppConfig)} | set(_FILE_KEYS), "")
    camera = _build(CameraConfig, raw.get("camera"), "camera")   # general (type + shared settings)

    gige_raw = dict(_section(raw.get("gige"), "gige"))
    roi_raw = gige_raw.pop("roi", None)
    gige = _build(GigeConfig, gige_raw, "gige")
    gige.roi = _build(ROI, roi_raw, "gige.roi") if roi_raw else None
    usb = _build(UsbConfig, raw.get("usb"), "usb")
    usb.control_protocol = str(usb.control_protocol or "").strip().lower()
    usb.control_device = str(usb.control_device or "").strip()
    if usb.control_protocol and usb.control_protocol not in CONTROL_PROTOCOLS:
        raise ValueError(f"usb.control_protocol: expected one of {CONTROL_PROTOCOLS}, "
                         f"got {usb.control_protocol!r}")
    if usb.control_protocol and not usb.control_device:
        raise ValueError(f"usb.control_device: required with control_protocol {usb.control_protocol!r} "
                         f"(e.g. /dev/serial/by-id/usb-FLIR_Boson_<sn>-if00)")
    if usb.control_device and not usb.control_protocol:
        raise ValueError("usb.control_protocol: required with control_device (which protocol does it speak?)")
    rtsp = _build(RtspConfig, raw.get("rtsp"), "rtsp")
    rtsp.timestamps = str(rtsp.timestamps or "auto").strip().lower()
    if rtsp.timestamps not in RTSP_TIMESTAMPS:
        raise ValueError(f"rtsp.timestamps: expected one of {RTSP_TIMESTAMPS}, got {rtsp.timestamps!r}")
    for key in ("url", "user", "password", "protocols", "decoder"):   # `password: 1234` is an int in YAML
        value = getattr(rtsp, key)
        setattr(rtsp, key, "" if value is None else str(value))
    if camera.type == "rtsp" and not re.match(r"rtsp[a-z]*://[^/]", rtsp.url):
        raise ValueError("rtsp.url: expected rtsp://[user:password@]host[:port]/path")   # may hold a password
    shm = _build(ShmConfig, raw.get("shm"), "shm")
    shm.framing = str(shm.framing or "raw").strip().lower()
    if shm.framing not in SHM_FRAMINGS:
        raise ValueError(f"shm.framing: expected one of {SHM_FRAMINGS}, got {shm.framing!r}")
    if not shm.socket_path:
        raise ValueError("shm.socket_path: required for camera.type: shm (the writer's shmsink socket)")
    replay = _build(ReplayConfig, raw.get("replay"), "replay")
    if replay.proxy is not None and not isinstance(replay.proxy, dict):
        raise ValueError("replay.proxy: expected an artifact provenance mapping")
    if replay.sessions is not None:
        if (not isinstance(replay.sessions, list) or not replay.sessions
                or any(not isinstance(s, str) or not s or s in (".", "..")
                       or any(c in s for c in "/\\*?[]") for s in replay.sessions)
                or len(set(replay.sessions)) != len(replay.sessions)):
            raise ValueError("replay.sessions: expected a nonempty list of unique exact session prefixes")
        if replay.run:
            raise ValueError("replay.run and replay.sessions are mutually exclusive")
    pcap = _build(PcapConfig, raw.get("pcap"), "pcap")
    # Playback knobs that would otherwise fail late or silently: a negative speed is meaningless
    # (0 = as fast as the pipeline drains), and an unset pcap path surfaced as a bare
    # FileNotFoundError('') deep in the parser instead of naming the knob.
    for block, sc in (("replay", replay), ("pcap", pcap)):
        if sc.speed < 0:
            raise ValueError(f"{block}.speed: must be >= 0 (0 = as fast as the pipeline drains), "
                             f"got {sc.speed!r}")
    if replay.gap_max_s < 0:
        raise ValueError(f"replay.gap_max_s: must be >= 0 (0 = play recorded gaps verbatim), "
                         f"got {replay.gap_max_s!r}")
    if camera.type == "pcap" and not pcap.path:
        raise ValueError("pcap.path: required for camera.type: pcap (the .pcap/.pcapng file to replay)")

    # Overlay the GENERAL camera settings onto each source's effective config -- the source code reads
    # frame_rate/reconnect from its own block, but the YAML sets them ONCE under `camera:`. frame_rate
    # only overrides when actually given (else each source keeps its sensible default). The playback
    # sources (replay/pcap) derive their rate from the recorded data and never reconnect, so only the
    # frame_rate override slot applies to them.
    for sc in (gige, usb, rtsp, shm):
        if camera.frame_rate is not None:
            sc.frame_rate = camera.frame_rate
        sc.reconnect = camera.reconnect
        sc.reconnect_timeout_s = camera.reconnect_timeout_s
    for sc in (replay, pcap):
        if camera.frame_rate is not None:
            sc.frame_rate = camera.frame_rate

    defaults = TransportConfig()
    tr_raw = _section(raw.get("transport"), "transport")
    _check_keys(tr_raw, {f.name for f in fields(TransportConfig)}, "transport")
    transport_cfg = TransportConfig(
        plugin_endpoint=_merge_endpoint(tr_raw.get("plugin_endpoint"), defaults.plugin_endpoint,
                                        "transport.plugin_endpoint"),
        raw_endpoint=_merge_endpoint(tr_raw.get("raw_endpoint"), defaults.raw_endpoint, "transport.raw_endpoint"),
    )

    plugins = []
    for p in (raw.get("plugins") or []):
        if not isinstance(p, dict) or "name" not in p:
            continue
        reserved = ("name", "enabled", "command", "restart", "isolation", "params")
        # Params live in a nested `params:` map (the documented shape, what every sensor config and
        # tools/sensor_env.py use); bare top-level extras are still collected as a fallback.
        nested = p.get("params") if isinstance(p.get("params"), dict) else {}
        flat = {k: v for k, v in p.items() if k not in reserved}
        where = f"plugins.{p['name']}"
        for key in flat:                       # any other name is a parameter for the plugin
            if _typo_of(str(key), reserved) is not None:
                raise ValueError(f"{where}.{key}: did you mean {_typo_of(str(key), reserved)!r}? (a plugin "
                                 f"parameter of that name goes under `params:`)")
        enabled, restart = (p.get(k) if p.get(k) is not None else True for k in ("enabled", "restart"))
        plugins.append(PluginConfig(
            name=p["name"], enabled=parse_bool(enabled, where + ".enabled"),
            command=p.get("command"), restart=parse_bool(restart, where + ".restart"),
            isolation=str(p.get("isolation") or "process"),
            params={**flat, **nested}))

    control = _build(ControlConfig, raw.get("control"), "control")
    # _coerce only checks numeric fields; a typo'd state would otherwise boot the wrong way silently.
    control.initial_state = str(control.initial_state or "active").strip().lower()
    if control.initial_state not in LIFECYCLE_STATES:
        raise ValueError(f"ControlConfig.initial_state: expected one of {LIFECYCLE_STATES}, "
                         f"got {control.initial_state!r}")

    pb = _build(PlaybackConfig, raw.get("playback"), "playback")
    pb.initial_state = str(pb.initial_state or "playing").strip().lower()
    if pb.initial_state not in PLAYBACK_STATES:
        raise ValueError(f"playback.initial_state: expected one of {PLAYBACK_STATES}, "
                         f"got {pb.initial_state!r}")
    pb.on_finish = str(pb.on_finish or "auto").strip().lower()
    if pb.on_finish not in PLAYBACK_ON_FINISH:
        raise ValueError(f"playback.on_finish: expected one of {PLAYBACK_ON_FINISH}, got {pb.on_finish!r}")
    if pb.from_s is not None and pb.from_s < 0:
        raise ValueError(f"playback.from_s: must be >= 0 (seconds from the epoch), got {pb.from_s!r}")
    if pb.to_s is not None and pb.to_s <= (pb.from_s or 0):
        raise ValueError(f"playback.to_s: must be > from_s ({pb.from_s or 0}), got {pb.to_s!r}")

    return AppConfig(
        camera=camera,
        gige=gige,
        usb=usb,
        rtsp=rtsp,
        shm=shm,
        replay=replay,
        pcap=pcap,
        recording=_build(RecordingConfig, raw.get("recording"), "recording"),
        preview=_build(PreviewConfig, raw.get("preview"), "preview"),
        transport=transport_cfg,
        control=control,
        health=_parse_health(raw.get("health")),
        playback=pb,
        plugins=plugins,
    )


def _parse_health(data) -> HealthConfig:
    """HealthConfig with the nested maps validated here, naming the offending key: a typo'd limit
    would otherwise never fire and a typo'd provider would silently never run."""
    h = _build(HealthConfig, data, "health")
    h.providers = {} if h.providers is None else h.providers
    h.limits = {} if h.limits is None else h.limits
    for name in ("interval_s", "stale_after_s", "stall_after_s"):
        if getattr(h, name) <= 0:
            raise ValueError(f"health.{name}: must be > 0, got {getattr(h, name)!r}")
    if not isinstance(h.providers, dict):
        raise ValueError(f"health.providers: expected a map of provider -> settings, got {h.providers!r}")
    providers = {}
    for name, settings in h.providers.items():
        if name not in HEALTH_PROVIDERS:
            raise ValueError(f"health.providers.{name}: unknown provider (known: {', '.join(HEALTH_PROVIDERS)})")
        settings = dict(settings or {})
        en = settings.get("enabled", "auto")
        en = en.strip().lower() if isinstance(en, str) else en
        if en not in HEALTH_AUTO:
            raise ValueError(f"health.providers.{name}.enabled: expected auto|true|false, got {en!r}")
        settings["enabled"] = en
        feats = settings.get("features") or {}
        if not isinstance(feats, dict) or not all(isinstance(k, str) and isinstance(v, str)
                                                  for k, v in feats.items()):
            raise ValueError(f"health.providers.{name}.features: expected a map of value name -> "
                             f"feature name, got {feats!r}")
        settings["features"] = feats
        providers[name] = settings
    h.providers = providers
    if not isinstance(h.limits, dict):
        raise ValueError(f"health.limits: expected a map of value name -> thresholds, got {h.limits!r}")
    limits = {}
    for key, rule in h.limits.items():
        if not isinstance(rule, dict) or not rule:
            raise ValueError(f"health.limits.{key}: expected a map of warn_above/error_above/"
                             f"warn_below/error_below, got {rule!r}")
        out = {}
        for bound, t in rule.items():
            if bound not in ("warn_above", "error_above", "warn_below", "error_below"):
                raise ValueError(f"health.limits.{key}.{bound}: unknown bound (expected warn_above, "
                                 f"error_above, warn_below or error_below)")
            if isinstance(t, bool) or not isinstance(t, (int, float)):
                raise ValueError(f"health.limits.{key}.{bound}: expected a number, got {t!r}")
            out[bound] = float(t)
        limits[str(key)] = out
    h.limits = limits
    return h


def health_file(cfg: AppConfig) -> str:
    """Where the latest health snapshot is written ("" = off): next to the transport sockets by
    default -- the per-sensor socket volume every bridge container already mounts."""
    if not cfg.health.write_file:
        return ""
    if cfg.health.file:
        return cfg.health.file
    sock_dir = os.path.dirname(cfg.transport.plugin_endpoint.socket_path) or "/tmp/cam"
    return os.path.join(sock_dir, "health.json")


def hold_on_finish(cfg: AppConfig) -> bool:
    """Whether a finished playback keeps the process up (docs/PLAYBACK.md `finished`): explicit
    hold/exit, else hold exactly when the control plane could restart it."""
    if cfg.playback.on_finish == "hold":
        return True
    if cfg.playback.on_finish == "exit":
        return False
    return bool(cfg.control.enabled)


def lifecycle_state_file(cfg: AppConfig) -> str:
    """Where the last commanded lifecycle state is remembered across a crash restart: next to the
    transport sockets by default (the external per-sensor socket volume outlives the container)."""
    if cfg.control.state_file:
        return cfg.control.state_file
    sock_dir = os.path.dirname(cfg.transport.plugin_endpoint.socket_path) or "/tmp/cam"
    return os.path.join(sock_dir, "lifecycle.state")


def resolve_recording_dir(output_dir: str, rig_data_dir: str = "", instance: str = "") -> str:
    """Resolve the recording dir for a deploy (cam-up/rig set the env; a bare run passes nothing).

    Semantics follow the SHAPE of output_dir -- no magic values:
      ""        -> the managed default: <root>[/runs/<id>]/recordings[/<instance>]
      relative  -> a subdir under that managed recordings root, REPLACING the <instance> segment:
                   <root>[/runs/<id>]/recordings/<output_dir>  ('.' = the recordings root itself;
                   a path that escapes the root is warned about and the default layout is used)
      absolute  -> a VERBATIM pin: no data-root rooting, no run registry, no instance subdir. It
                   must live under a bind-mounted path (in a rig deploy: under RIG_DATA_DIR) or the
                   recordings die with the container's writable layer.

    rig exports RIG_DATA_DIR -- an ABSOLUTE host data root, bind-mounted into the core at the same path --
    so rooting the recording dir there keeps recordings OFF the repo, and a `rig bake` leaves the absolute
    path literal instead of pulling it into the deployment artifact. cam-up exports CAM_INSTANCE, which
    namespaces a per-sensor subdir so cameras sharing one data dir don't collide. Without a data root
    the recordings root falls back to /data/recordings (the dev bind).

    Run registry (rig ROADMAP 3c): when the data root carries one -- a `current` symlink marking the
    open run, with a RELATIVE target `runs/<id>` so it resolves in-container because the WHOLE root is
    bind-mounted -- recordings land inside it: `<root>/runs/<id>/recordings[/<instance>]`. Resolved
    ONCE, here, at process start: pinning the run means a rotation can never move a live recorder's
    next segment out from under it (rig's side of the deal: it refuses to rotate while our stack
    runs). A restarted container re-resolves and lands in the NEW open run. Flat `<root>/recordings`
    when no registry exists -- the same convention as rig-infra's bag loggers. A registry we cannot
    trust (a dangling `current`, or a target escaping the root -- which in-container may not even be a
    mounted path) is warned about and recorded FLAT: real host storage beats layout fidelity."""
    out = (output_dir or "").strip()
    if out.startswith("/"):
        if out.rstrip("/") == "/data/recordings":
            # The pre-v1.6 sentinel: this exact path used to MEAN "the managed default" and was
            # transformed (data root, run registry, <instance> subdir). Now it pins verbatim like
            # any other absolute path -- flag it so an un-migrated config doesn't silently lose
            # run-registry placement and per-sensor namespacing.
            log.warning("output_dir '/data/recordings' now pins that exact path (no data root, run "
                        "registry, or per-instance subdir); leave output_dir unset for the managed "
                        "default, or use a relative path for a subdir under it")
        return out
    rdd = (rig_data_dir or "").strip().rstrip("/")
    root = rdd
    if rdd:
        current = os.path.join(rdd, "current")
        if os.path.exists(current):
            run = os.path.realpath(current)
            if run.startswith(os.path.realpath(rdd) + os.sep):
                root = run
            else:
                log.warning("run registry ignored: %s resolves outside the data root (%s) -- an "
                            "unmounted path in-container would swallow recordings; recording flat "
                            "under %s", current, run, rdd)
        elif os.path.islink(current):
            log.warning("run registry ignored: %s is a dangling symlink -- recording flat under %s",
                        current, rdd)
    base = f"{root}/recordings" if rdd else "/data/recordings"
    if out:   # relative: a subdir under the managed recordings root, replacing <instance>
        joined = os.path.normpath(os.path.join(base, out))
        if joined == base or joined.startswith(base + os.sep):
            return joined
        log.warning("relative output_dir %r escapes the recordings root (%s); using the default "
                    "layout instead", output_dir, base)
    inst = (instance or "").strip()
    return f"{base}/{inst}" if inst else base


def resolve_input_path(path: str, input_dir: str = "") -> str:
    """Resolve a playback source's input path (pcap.path / replay.path) for a deploy.

    Semantics follow the SHAPE of the path, mirroring resolve_recording_dir -- no magic values:
      ""        -> "" (untouched; camera.type: pcap already errors on an unset path at load)
      absolute  -> a VERBATIM pin. cam-up bind-mounts that exact host path into the core at the
                   SAME path (docker-compose.input.yml), so the config names ONE path that is
                   true on the host and in the container, and a `rig bake` leaves it literal
                   instead of pulling a host layout into the deployment artifact.
      relative  -> resolved under the input mount: <input_dir>/<path>. A bare `thermal.pcapng`
                   is the common shape -- the capture is one of several in a shared captures
                   directory, and only the FOLDER is deployment-specific.

    cam-up exports CAM_INPUT_DIR into the container as the container-side path of that mount
    (/input by default, or the host dir self-mapped when CAM_INPUT_DIR is an absolute host path).
    Without it -- a bare `docker run` -- a relative path falls back to /input, which is the mount
    point the README and config/pcap-thermal.yaml have always documented by hand.

    No filesystem probing here: existence is a RUNTIME fact on the target (the source fails
    legibly naming the resolved path), never a bake-box probe -- same rule as the usb device
    overlay."""
    p = (path or "").strip()
    if not p or p.startswith("/"):
        return p
    root = (input_dir or "").strip().rstrip("/") or "/input"
    return f"{root}/{p}"


def unique_run_prefix(output_dir: str, name_prefix: str, _now=None) -> str:
    """Return a per-RUN recording prefix `<name_prefix>-<UTC stamp>` that collides with nothing
    already in `output_dir`.

    The recorder writes `<prefix>-%05d.mkv` (splitmuxsink restarts numbering at 00000) and the
    sidecar truncates `<prefix>.csv`/`.json` on open -- so a fixed prefix means every service
    restart (e.g. compose `restart: unless-stopped` after a crash) OVERWRITES the previous run's
    data. Stamping the prefix per run turns restarts into new runs side by side. A restart loop
    faster than the 1 s stamp resolution gets a `.N` suffix instead of a collision."""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime(_now))
    base = f"{name_prefix}-{stamp}"
    try:
        existing = os.listdir(output_dir)
    except OSError:
        return base                                        # dir not there yet -> nothing to collide with
    candidate, n = base, 1
    while any(e.startswith(candidate) for e in existing):
        n += 1
        candidate = f"{base}.{n}"
    return candidate


def load_config(path: str) -> AppConfig:
    import yaml  # imported lazily so the module is usable without PyYAML installed
    with open(path) as f:
        return parse_config(yaml.safe_load(f) or {})
