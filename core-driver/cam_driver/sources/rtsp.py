"""RTSP capture source (a GstPipelineSource).

RTSP delivers ENCODED video (H.264/H.265/MJPEG over RTP), so it's a dual-output encoded source --
exactly like USB-MJPEG, just a different head: `rtspsrc ! <rtp depay> ! tee`. The recording
stream-copies the delivered bitstream (faithful to what arrived); the decode branch feeds raw to
consumers. All the tee correlation / stamping / dual delivery is the shared base.

Self-configuring: a lightweight `rtspsrc ! parsebin` pre-flight probe (open(), depay+parse only --
no decode) reads the live stream's codec + resolution, so the config needn't track the camera (it can
switch codec/res out from under us -- e.g. H.265 720p -> H.264 4K). Config is fallback.

Only the video stream is set up: most IP cameras also offer audio and ONVIF metadata, which would
cost bandwidth for nothing and, listed first, used to hide the video from the probe.

Timestamps: RTCP sender reports give each frame the camera's wall clock (add-reference-timestamp-meta,
gst>=1.24). It is used once it has passed a check against the reports themselves (rtpclock.py), because
some cameras stamp frames at a nominal rate they do not deliver; those keep arrival time.
"""
from __future__ import annotations

import logging
import threading
import time
from collections import deque
from urllib.parse import unquote, urlsplit

import gi
gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst

from ..formats import encoded_info, select_decoder
from ..timestamps import TimestampSource
from .base import SourceConfigChanged
from .gstbase import GstPipelineSource
from .rtpclock import NTP_EPOCH_OFFSET_NS, ClockHandover, RtpClockCheck, sender_report_unix_ns

log = logging.getLogger(__name__)

# RTP depayloader per codec (rtspsrc -> depay -> tee); the keys are also the RTP encoding names.
_RTP_DEPAY = {"H264": "rtph264depay", "H265": "rtph265depay",
              "MJPEG": "rtpjpegdepay", "JPEG": "rtpjpegdepay"}

# parsed elementary-stream caps name -> our codec string.
_CAPS_CODEC = {"video/x-h264": "h264", "video/x-h265": "h265",
               "image/jpeg": "mjpeg", "video/x-jpeg": "mjpeg"}

# Video arriving for this long without one decoded picture: `decoder: auto` gives up on the hardware
# decoder. Longer than the longest keyframe interval met (20 s), because until a keyframe no decoder shows
# a stream joined in the middle.
_NO_PICTURE_S = 25.0

# This many frames that belong before one already received, within so many frames, are B-frames. (A jitter
# buffer that starts over steps back once.)
_REORDERED = 3
_REORDERED_WITHIN = 100


class ProbeError(RuntimeError):
    """The live-stream probe got no usable video description; the message says why."""


def split_credentials(url):
    """(url without its user:password@, user, password). They go to rtspsrc as properties, so the URL
    that reaches the log, the launch string and GStreamer's error messages never carries them."""
    netloc = urlsplit(url).netloc
    if "@" not in netloc:
        return url, "", ""
    info = netloc.rpartition("@")[0]
    user, _, password = info.partition(":")
    return url.replace(info + "@", "", 1), unquote(user), unquote(password)


def _setup_rtspsrc(src, url, user, password, depay=None):
    """Properties that must not go through a launch string (an RTSP path may hold `!`, spaces, quotes),
    and the stream choice: the first video stream we can take -- with `depay`, that payload only."""
    src.set_property("location", url)
    if user:
        src.set_property("user-id", user)
        src.set_property("user-pw", password)
    chosen = []

    def on_select(_src, num, caps):
        s = caps.get_structure(0)
        media, encoding = s.get_string("media"), (s.get_string("encoding-name") or "").upper()
        fits = _RTP_DEPAY.get(encoding)
        take = (media == "video" and fits is not None and depay in (None, fits)
                and (not chosen or chosen[0] == num))   # asked again when UDP falls back to TCP
        if take and not chosen:
            chosen.append(num)
        elif not take:
            log.info("rtsp: not requesting stream %d (%s %s)", num, media, encoding or "?")
        return take
    src.connect("select-stream", on_select)


def _probe_rtsp(url, protocols="", timeout_s=8, *, user="", password="", stop=None):
    """Lightweight live-stream probe -> (codec, width, height, fps); raises ProbeError with the reason.

    `rtspsrc ! parsebin`: parsebin auto-plugs the RTP depayloader + bitstream parser but NO decoder,
    so we read codec + geometry off the PARSED elementary-stream caps without decoding a single frame.
    This is far lighter than gst-discoverer (which auto-plugs a full decoder -- on Jetson that spins up
    NVDEC and waits to decode a keyframe, 2-11s + a second heavy session that contends with the main
    connection). parsebin usually negotiates caps straight from the SDP's sprop parameter sets (no media
    wait at all); worst case it waits for the first in-band SPS. Uses the SAME transport as the real
    connection so a UDP-blocked (Docker NAT) path probes over TCP too.

    Waits on the bus, not on a main loop: this also runs on the reconnect thread, and `stop` (the
    pipeline's shutdown event) must be able to cut it short."""
    proto = f" protocols={protocols}" if protocols else ""
    try:
        pipeline = Gst.parse_launch(f"rtspsrc name=src latency=0{proto} ! parsebin name=pb")
        _setup_rtspsrc(pipeline.get_by_name("src"), url, user, password)
    except (GLib.Error, TypeError) as e:   # missing element, bad protocols value
        raise ProbeError(f"probe pipeline failed to build: {e}") from e
    result = []
    found = threading.Event()

    def read_caps(caps) -> bool:
        if not caps or not caps.get_size():
            return False
        s = caps.get_structure(0)
        codec = _CAPS_CODEC.get(s.get_name())
        okw, w = s.get_int("width")
        okh, h = s.get_int("height")
        if not codec or not (okw and okh and w > 0 and h > 0):
            return False
        okf, fn, fd = s.get_fraction("framerate")
        result.append((codec, int(w), int(h), fn / fd if (okf and fd) else 0.0))
        found.set()
        return True

    def on_pad(_pb, pad):
        if read_caps(pad.get_current_caps()):    # often already negotiated from the SDP sprop sets
            return
        # not yet: pull data into a fakesink so the parser negotiates, and catch the CAPS event
        sink = Gst.ElementFactory.make("fakesink")
        sink.set_property("sync", False)
        pipeline.add(sink)
        sink.sync_state_with_parent()
        pad.link(sink.get_static_pad("sink"))

        def on_event(_p, info):
            ev = info.get_event()
            if ev.type == Gst.EventType.CAPS and read_caps(ev.parse_caps()):
                return Gst.PadProbeReturn.REMOVE
            return Gst.PadProbeReturn.OK
        pad.add_probe(Gst.PadProbeType.EVENT_DOWNSTREAM, on_event)

    pipeline.get_by_name("pb").connect("pad-added", on_pad)
    bus = pipeline.get_bus()
    deadline = time.monotonic() + timeout_s
    reason = f"no parsable video stream within {timeout_s}s"
    try:
        pipeline.set_state(Gst.State.PLAYING)
        while not found.is_set() and time.monotonic() < deadline:
            if stop is not None and stop.is_set():
                reason = "stopping"
                break
            msg = bus.timed_pop_filtered(20 * Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is not None:
                reason = (msg.parse_error()[0].message if msg.type == Gst.MessageType.ERROR
                          else "the server ended the stream")
                break
    finally:
        pipeline.set_state(Gst.State.NULL)
    if result:
        return result[0]
    raise ProbeError(reason)


class RtspSource(GstPipelineSource):
    def __init__(self, cfg):   # cfg = config.RtspConfig
        super().__init__()
        self.cfg = cfg
        # Liveness watchdog (base GstPipelineSource): reopen the stream if it stalls / never delivers.
        self._reconnect = bool(getattr(cfg, "reconnect", True))
        self._reconnect_timeout_s = float(getattr(cfg, "reconnect_timeout_s", 5.0))
        self._url, user, password = split_credentials(cfg.url)
        self._user, self._password = cfg.user or user, cfg.password or password
        # codec/geometry are RESOLVED in open(): a live probe (default) wins over these config
        # fallbacks, and _enc/_depay are computed there once the codec is known.
        self._codec = (cfg.codec or "").lower()
        self._width = int(cfg.width)
        self._height = int(cfg.height)
        self._probed = False                             # a probe has succeeded: the camera answers probes
        self._enc = None
        self._depay = None
        self._ntp_enabled = False                        # set in _configure_pipeline (gst>=1.24)
        self._ntp_anchor = None                          # (buf_pts, ntp_ns): last frame that had the meta
        self._clock = RtpClockCheck()                    # keeps its verdict across reconnects
        self._handover = ClockHandover()                 # ... and so does this its place between the clocks
        self._software_decode = False                    # `decoder: auto` gave up on the hardware one
        self._no_picture_logged = False
        self._newest_pts = None                          # B-frame detection: see _note_order
        self._steps_back = deque(maxlen=_REORDERED)      # frame ids
        self._reordered = self._reordered_logged = False
        # (packet counters of the RTSP sessions before this one, this one's jitterbuffer): ONE attribute,
        # so the health thread never adds a session's counters to themselves.
        self._rtp = ({}, None)

    def _probe(self):
        found = _probe_rtsp(self._url, self.cfg.protocols, user=self._user, password=self._password,
                            stop=self.stop_event)
        self._probed = True
        return found

    def open(self) -> None:
        super().open()
        # Self-configure from the LIVE stream. Config is only a fallback (probe disabled, or camera
        # unreachable). This is what lets the camera change codec/res without a config edit.
        if self.cfg.probe:
            try:
                self._codec, self._width, self._height, fps = self._probe()
                # The rate is what the bitstream header CLAIMS; health reports the measured one.
                log.info("rtsp probe: %s -> codec=%s %dx%d, nominal %.4g fps (parsed from the live stream, "
                         "no decode)", self._url, self._codec, self._width, self._height, fps)
            except ProbeError as e:
                log.warning("rtsp probe of %s failed (%s); falling back to configured codec=%s %dx%d",
                            self._url, e, self._codec, self._width, self._height)
        self._enc = encoded_info(self._codec)
        self._depay = _RTP_DEPAY.get(self._codec.upper())
        if self._enc is None or self._depay is None:
            raise ValueError(f"unsupported rtsp codec {self._codec!r} (known: h264, h265, mjpeg)")
        log.info("rtsp source: %s codec=%s %dx%d -> stream-copy record + decode for consumers",
                 self._url, self._codec, self._width, self._height)

    def reopen(self) -> None:
        # RE-PROBE before rebuilding. reopen() otherwise reuses the codec/geometry resolved at
        # open() -- but if the boot-time probe MISSED (camera still powering up -> config fallbacks)
        # or the camera changed modes, a rebuild with stale parameters can never negotiate and the
        # watchdog would reopen forever while the sensor stays dark. The old session is already torn
        # down here, so the lightweight parsebin probe isn't contending with a live stream.
        if self.cfg.probe:
            try:
                codec, w, h, _fps = self._probe()
            except ProbeError as e:
                # A camera that has answered probes and now does not is away: raising hands the retry to
                # the pipeline's backoff. One that never has may still play (its geometry is pinned).
                if self._probed:
                    raise ConnectionError(f"{self._url}: {e}") from e
                log.warning("rtsp probe of %s failed (%s); trying the configured stream", self._url, e)
            else:
                if (codec, w, h) != (self._codec, self._width, self._height):
                    raise SourceConfigChanged(
                        f"rtsp stream is now codec={codec} {w}x{h}, but the pipelines were built "
                        f"for codec={self._codec} {self._width}x{self._height}")
        # The rebuilt pipeline restarts the PTS timeline, so drop the NTP extrapolation anchor (it's
        # keyed on the old PTS). The first frame after reconnect re-anchors from its RTCP->NTP meta.
        self._ntp_anchor = None
        self._clock.restart()
        self._newest_pts, self._reordered = None, False
        self._steps_back.clear()
        super().reopen()

    def stop(self) -> None:
        self._rtp = (self._packets(), None)   # while the jitterbuffer still has them
        super().stop()

    def _no_picture_s(self) -> float:
        """How long video has been arriving without a decoded picture (0: not decoding, or no video)."""
        if not self._started or not self._raw_output_required or self._last_data_ns == 0:
            return 0.0
        return max(0, self._last_data_ns - max(self._start_ns, self._last_raw_ns)) / 1e9

    def is_disconnected(self) -> bool:
        """... or this connection must be rebuilt with the software decoder. A stream with no keyframes
        (rolling intra refresh: the SIYI ZR30 in H.265 mode) never starts on NVDEC; avdec shows it."""
        if super().is_disconnected():
            return True
        waited = self._no_picture_s()
        if waited < _NO_PICTURE_S:
            self._no_picture_logged = False
            return False
        if self.cfg.decoder != "software" and not self._software_decode and self._hw_decode_available():
            self._software_decode = True
            log.warning("rtsp: %.0fs of video and no picture from the hardware decoder; using the software decoder "
                        "from now on (`rtsp.decoder: software` starts there)", waited)
            return True
        if not self._no_picture_logged:       # reopening would change nothing, and interrupt the recording
            self._no_picture_logged = True
            log.error("rtsp: %.0fs of video and no picture from the decoder; consumers get nothing. Does the "
                      "camera send keyframes?", waited)
        return False

    def _pipeline_desc(self) -> str:
        caps, parser, sw_decoder = self._enc
        w, h = self._width, self._height
        # async=false on both appsinks. By default a pipeline is not PLAYING until EVERY sink has had a
        # buffer. Joining a stream between two keyframes, the decode sink gets none until the next one, while
        # the encoded sink holds its first buffer waiting for PLAYING: its queue (1 s) fills, the tee stops,
        # and the keyframe that would have released it all never comes through.
        decode_branch = ""
        if self._raw_output_required:
            decoder, conv = select_decoder(
                sw_decoder, self._hw_decode_available(),
                "software" if self._software_decode else self.cfg.decoder)
            log.info("rtsp decode branch: %s ! %s (%s)", decoder, conv,
                     "HW NVDEC" if decoder == "nvv4l2decoder" else "software")
            # A slow decoder must not backpressure the faithful recording branch.
            decode_branch = (
                f"st. ! queue leaky=downstream max-size-buffers=8 ! {parser} ! {decoder} ! {conv} ! "
                f"video/x-raw,format=I420,width={w},height={h} ! "
                f"appsink name=rawsink emit-signals=true max-buffers=4 drop=true sync=false async=false ")
        else:
            log.info("rtsp: raw outputs disabled; recording without decoding")
        # Parse in the DECODE branch only (after the tee), not pre-tee: the decoder needs a parser
        # ahead of it, while the encoded branch must hand the recorder the RAW depayed bitstream so the
        # recorder's own parser frames it exactly once. A pre-tee parser would frame it twice (here + the
        # recorder). Mirrors the working UsbSource structure. rtspsrc is named so _configure_pipeline can
        # turn on the RTCP->NTP reference meta (gst>=1.24); the NTP stamp rides the pre-tee buffer, so the
        # stamp probe there gives BOTH the recording and the live consumers the same wall-clock stamp.
        # The location and credentials are set as properties there too (_setup_rtspsrc).
        proto = f" protocols={self.cfg.protocols}" if self.cfg.protocols else ""
        return (
            f"rtspsrc name=src latency={int(self.cfg.latency_ms)}{proto} ! "
            f"{self._depay} ! tee name=st "
            f"{decode_branch}"
            # encoded branch must-not-drop: it's the faithful recording
            f"st. ! queue ! appsink name=encsink emit-signals=true max-buffers=8 drop=false sync=false async=false"
        )

    def _configure_pipeline(self) -> None:
        """Point rtspsrc at the camera's video stream, and enable add-reference-timestamp-meta when the
        running GStreamer supports it (gst>=1.24, i.e. JP7) so each buffer carries the camera's RTCP->NTP
        wall-clock as a GstReferenceTimestampMeta. It only ATTACHES metadata -- PTS/pipeline timing is
        untouched (no ntp-sync re-timing). On gst<1.24 the property is absent and we silently keep
        arrival timestamps."""
        src = self._pipeline.get_by_name("src")
        _setup_rtspsrc(src, self._url, self._user, self._password, self._depay)
        src.connect("new-manager", self._on_manager)
        if self.cfg.timestamps == "arrival":
            self._ntp_enabled = False
            log.info("rtsp: arrival timestamps (rtsp.timestamps: arrival)")
        elif src.find_property("add-reference-timestamp-meta") is not None:
            src.set_property("add-reference-timestamp-meta", True)
            self._ntp_enabled = True
            log.info("rtsp: RTCP->NTP provenance enabled (add-reference-timestamp-meta)")
        else:
            log.info("rtsp: no add-reference-timestamp-meta on this GStreamer (<1.24); arrival timestamps")

    # ---- the RTP session (rtspsrc's rtpbin) ----------------------------------
    def _on_manager(self, _src, rtpbin) -> None:
        rtpbin.connect("new-jitterbuffer", self._on_jitterbuffer)
        rtpbin.connect("pad-added", self._on_manager_pad)

    def _on_jitterbuffer(self, _bin, jitterbuffer, _session, _ssrc) -> None:
        self._rtp = (self._rtp[0], jitterbuffer)

    def _on_manager_pad(self, _bin, pad) -> None:
        if pad.get_name().startswith("recv_rtcp_sink"):
            pad.add_probe(Gst.PadProbeType.BUFFER, self._on_rtcp)

    def _on_rtcp(self, _pad, info) -> Gst.PadProbeReturn:
        unix_ns = sender_report_unix_ns(info.get_buffer().extract_dup(0, 20))
        if unix_ns is not None:
            self._clock.report(unix_ns, time.monotonic_ns())
        return Gst.PadProbeReturn.OK

    def _packets(self) -> dict:
        """Running packet counters: this session's jitterbuffer on top of the earlier sessions'."""
        before, jitterbuffer = self._rtp
        total = dict(before)
        if jitterbuffer is not None:
            stats = jitterbuffer.get_property("stats")
            for key, field in (("rtp.packets", "num-pushed"), ("rtp.packets_lost", "num-lost"),
                               ("rtp.packets_late", "num-late")):
                ok, n = stats.get_uint64(field)
                if ok:
                    total[key] = total.get(key, 0) + int(n)
        return total

    def link_stats(self) -> dict:
        out = self._packets()
        offset = self._handover.offset_ns
        if offset is not None:
            out["timestamp.clock_offset_s"] = round(offset / 1e9, 3)
        if self._raw_output_required:
            out["decode.no_picture_s"] = round(self._no_picture_s(), 1)
        out["video.b_frames"] = self._reordered
        return out

    # ---- frame order ---------------------------------------------------------
    def _stamp_probe(self, pad, info) -> Gst.PadProbeReturn:
        self._note_order(info.get_buffer().pts)
        return super()._stamp_probe(pad, info)

    def _note_order(self, pts) -> None:
        """Notice a camera that sends B-frames. Those arrive after the frame they are shown before, and the
        recording's timeline (CapturePipeline._pts_for) takes each for a clock that jumped back: the file
        plays too long, in jumps. The order is what counts: B slices alone need not change it."""
        if self._reordered or pts == Gst.CLOCK_TIME_NONE:
            return
        if self._newest_pts is None or pts >= self._newest_pts:
            self._newest_pts = pts
            return
        self._steps_back.append(self._frame_id)
        if len(self._steps_back) == _REORDERED and self._frame_id - self._steps_back[0] < _REORDERED_WITHIN:
            self._reordered = True
            if not self._reordered_logged:
                self._reordered_logged = True
                log.warning("rtsp: this camera sends B-frames (frames out of display order). Recordings of it get "
                            "WRONG TIMES: they play too long and in jumps, re-encoded or not. Turn B-frames off in "
                            "the camera's encoder settings.")

    # ---- capture time --------------------------------------------------------
    def _extract_capture(self, buf):
        """The camera's wall clock for this frame once that clock has passed its check and is near the host's
        (`auto`), or from the first sender report on (`ntp`). Until then, and for good if it fails: arrival.
        In between, ClockHandover's stamps, which count as SYSTEM."""
        if not self._ntp_enabled:
            return None, TimestampSource.SYSTEM
        ts, now, mono = self._camera_time(buf), time.time_ns(), time.monotonic_ns()
        auto, usable = self.cfg.timestamps == "auto", True
        if auto and ts is not None:
            if self._clock.error_ns is None and self._clock.frame(ts, mono):
                log.warning("rtsp: this camera's frame timestamps move %.2f s against its own clock: it stamps "
                            "frames at a nominal rate it does not deliver. Using arrival time instead (say so "
                            "with `rtsp.timestamps: arrival`).%s", abs(self._clock.error_ns) / 1e9,
                            " Frames before this one were stamped in the camera's time and are off by up to that "
                            "much; the sidecar's system_ns has their arrival time." if self._handover.on_camera
                            else "")
            usable = self._clock.trusted
        was_far = self._handover.far
        stamp = self._handover.stamp(ts, now, mono, usable=usable, force=not auto)
        if self._handover.far and not was_far:
            log.warning("rtsp: the camera's clock is %+.1f s from this host's; %s. Give both the same NTP server.",
                        self._handover.offset_ns / 1e9,
                        "using arrival time until they agree (`rtsp.timestamps: ntp` takes the camera's anyway)"
                        if auto else "its frames are stamped in the camera's time")
        if self._handover.on_camera:
            return stamp, TimestampSource.RTP_NTP
        return (None if stamp == now else stamp), TimestampSource.SYSTEM

    def _camera_time(self, buf):
        """Read the per-frame wall-clock the camera reports via RTCP, attached by rtspsrc as a
        GstReferenceTimestampMeta (reference 'timestamp/x-ntp', NTP epoch).

        Real cameras drop the meta on the odd frame (~1/s, around RTCP SR boundaries). Once we're
        locked onto the NTP timeline we must NOT fall back to wall-clock arrival for those frames --
        the camera clock is offset from wall-clock, so mixing the two injects large backward jumps.
        Instead extrapolate along the NTP timeline using the buffer PTS delta: rtspsrc puts PTS on the
        same reconstructed RTP/sender timeline as the NTP meta, so the two stay consistent (no sawtooth).
        Only before the FIRST meta (true warm-up) is there nothing to go on: None."""
        pts = int(buf.pts) if buf.pts != Gst.CLOCK_TIME_NONE else None
        meta = buf.get_reference_timestamp_meta()
        if meta is not None:
            ts = int(meta.timestamp)
            ref = meta.reference.to_string() if meta.reference else ""
            if "x-ntp" in ref:
                ts -= NTP_EPOCH_OFFSET_NS        # NTP (1900) -> Unix (1970)
            if pts is not None:
                self._ntp_anchor = (pts, ts)
            return ts
        if self._ntp_anchor is not None and pts is not None:
            a_pts, a_ts = self._ntp_anchor       # extrapolate on the NTP timeline via the PTS delta
            return a_ts + (pts - a_pts)
        return None

    @property
    def active_timestamp_source(self) -> str:
        trusted = self._ntp_enabled and self._clock.error_ns is None and (
            not self._handover.far or self.cfg.timestamps == "ntp")
        return TimestampSource.RTP_NTP.value if trusted else TimestampSource.SYSTEM.value

    def geometry(self):
        return (0, 0, self._width, self._height)

    def pixel_format(self) -> str:
        return "I420"

    @property
    def encoded_caps(self):
        return self._enc[0]

    @property
    def encoded_parser(self):
        return self._enc[1]
