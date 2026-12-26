"""RtspSource: login handling, stream choice, the probe, timestamps, the decoder fallback, and the
bus-driven reconnect (sources/rtsp.py, sources/gstbase.py).

The first half needs gi/GStreamer but no network. The second runs the source against
tools/fake_rtsp_server.py on a local port and needs GstRtspServer (python3 -c "gi.require_version(
'GstRtspServer', '1.0')"), plus x264enc for the H.264 ones; those skip where it is missing.

Run: python3 -m pytest core-driver/tests/test_rtsp_source.py
"""
import logging
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

try:
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import GLib, Gst
    from cam_driver.sources import rtsp as rtsp_mod
    from cam_driver.sources.base import SourceConfigChanged
    from cam_driver.sources.rtsp import ProbeError, RtspSource, _probe_rtsp, split_credentials
except (ImportError, ValueError) as e:
    pytest.skip(f"needs gi/GStreamer: {e}", allow_module_level=True)

from cam_driver.config import RtspConfig, parse_config
from cam_driver.sources.rtpclock import NTP_EPOCH_OFFSET_NS
from cam_driver.timestamps import TimestampSource

Gst.init(None)
SEC = 1_000_000_000
needs_rtspsrc = pytest.mark.skipif(Gst.ElementFactory.find("rtspsrc") is None, reason="no rtspsrc")


def _source(url="rtsp://127.0.0.1:9/x", **kw):
    return RtspSource(RtspConfig(url=url, **kw))


# ---- login ---------------------------------------------------------------------------
@pytest.mark.parametrize("url,expected", [
    ("rtsp://cam:554/a", ("rtsp://cam:554/a", "", "")),
    ("rtsp://bob:s3cret@cam/a?x=1", ("rtsp://cam/a?x=1", "bob", "s3cret")),
    ("rtsp://bob:p%40ss%2Fword@cam/a", ("rtsp://cam/a", "bob", "p@ss/word")),
    ("rtsp://bob@cam/a", ("rtsp://cam/a", "bob", "")),
    ("rtsp://bob:a@b@cam/a", ("rtsp://cam/a", "bob", "a@b")),
    ("rtsp://bob:pw@[fe80::1]:554/a@b", ("rtsp://[fe80::1]:554/a@b", "bob", "pw")),
])
def test_split_credentials(url, expected):
    assert split_credentials(url) == expected


@needs_rtspsrc
def test_the_password_never_reaches_the_log_or_the_launch_string(caplog, monkeypatch):
    def probe(url, *_a, **kw):
        assert (url, kw["user"], kw["password"]) == ("rtsp://127.0.0.1:9/x", "bob", "s3cret")
        raise ProbeError("Unauthorized")
    monkeypatch.setattr(rtsp_mod, "_probe_rtsp", probe)
    caplog.set_level(logging.DEBUG)
    s = _source("rtsp://bob:s3cret@127.0.0.1:9/x")
    s.open()
    s.configure()
    src = s._pipeline.get_by_name("src")
    assert (src.get_property("location"), src.get_property("user-id"), src.get_property("user-pw")) == (
        "rtsp://127.0.0.1:9/x", "bob", "s3cret")
    assert "s3cret" not in caplog.text and "s3cret" not in s._pipeline_desc()
    assert "s3cret" not in repr(s.cfg.__class__(password="s3cret"))


@needs_rtspsrc
def test_a_url_that_a_launch_string_would_mangle():
    s = _source("rtsp://127.0.0.1:9/live ! fakesink?a='b'&c=1", probe=False)
    s.open()
    s.configure()
    assert s._pipeline.get_by_name("src").get_property("location") == "rtsp://127.0.0.1:9/live ! fakesink?a='b'&c=1"


def test_config_checks():
    def cfg(**kw):
        return parse_config({"camera": {"type": "rtsp"}, "rtsp": kw}).rtsp
    assert cfg(url="rtsp://h/x").timestamps == "auto"
    assert cfg(url="rtsp://h/x", timestamps="Arrival").timestamps == "arrival"
    assert cfg(url="rtsp://h/x", user="bob", password=1234).password == "1234"
    with pytest.raises(ValueError, match="rtsp.timestamps"):
        cfg(url="rtsp://h/x", timestamps="gps")
    with pytest.raises(ValueError) as e:
        cfg(url="http://bob:s3cret@h/x")
    assert "s3cret" not in str(e.value)


# ---- which stream ----------------------------------------------------------------------
def _select(src, num, media, encoding):
    caps = Gst.Caps.from_string(f"application/x-rtp,media=(string){media},encoding-name=(string){encoding}")
    return src.emit("select-stream", num, caps)


@needs_rtspsrc
def test_only_the_first_usable_video_stream_is_requested():
    src = Gst.ElementFactory.make("rtspsrc")
    rtsp_mod._setup_rtspsrc(src, "rtsp://h/x", "", "")
    assert not _select(src, 0, "audio", "PCMA")
    assert not _select(src, 1, "application", "VND.ONVIF.METADATA")
    assert not _select(src, 2, "video", "VP8")
    assert _select(src, 3, "video", "H265")
    assert not _select(src, 4, "video", "H264"), "one video stream, not every profile"
    assert _select(src, 3, "video", "H265"), "asked again when UDP falls back to TCP"


@needs_rtspsrc
def test_the_main_connection_takes_the_stream_its_depayloader_is_for():
    src = Gst.ElementFactory.make("rtspsrc")
    rtsp_mod._setup_rtspsrc(src, "rtsp://h/x", "", "", "rtph264depay")
    assert not _select(src, 0, "video", "JPEG")
    assert _select(src, 1, "video", "H264")


# ---- the probe on a camera that does not answer ------------------------------------------
@pytest.fixture
def silent_server():
    """Accepts the connection and never says a word -- a camera that is still booting."""
    srv = socket.create_server(("127.0.0.1", 0))
    yield srv.getsockname()[1]
    srv.close()


@needs_rtspsrc
def test_a_refused_probe_reports_why_at_once():
    t0 = time.monotonic()
    with pytest.raises(ProbeError) as e:
        _probe_rtsp("rtsp://127.0.0.1:9/x", "tcp")
    assert time.monotonic() - t0 < 4 and "within" not in str(e.value)


@needs_rtspsrc
def test_shutdown_cuts_a_probe_short(silent_server):
    stop = threading.Event()
    threading.Timer(0.5, stop.set).start()
    t0 = time.monotonic()
    with pytest.raises(ProbeError, match="stopping"):
        _probe_rtsp(f"rtsp://127.0.0.1:{silent_server}/x", "tcp", stop=stop)
    assert time.monotonic() - t0 < 2


# ---- reopen ----------------------------------------------------------------------------
@needs_rtspsrc
def test_reopen_backs_off_for_a_camera_that_is_away_and_rebuilds_for_a_changed_one(monkeypatch):
    answer = [("h264", 640, 480, 25.0)]

    def probe(*_a, **_kw):
        if isinstance(answer[0], Exception):
            raise answer[0]
        return answer[0]
    monkeypatch.setattr(rtsp_mod, "_probe_rtsp", probe)
    s = _source()
    s.open()
    s.configure()
    s.reopen()
    answer[0] = ProbeError("Connection refused")
    with pytest.raises(ConnectionError, match="Connection refused"):
        s.reopen()
    answer[0] = ("h264", 1920, 1080, 25.0)
    with pytest.raises(SourceConfigChanged):
        s.reopen()


@needs_rtspsrc
def test_a_camera_that_never_answered_a_probe_is_still_tried_with_the_configured_stream(monkeypatch):
    def probe(*_a, **_kw):
        raise ProbeError("no parsable video stream within 8s")
    monkeypatch.setattr(rtsp_mod, "_probe_rtsp", probe)
    s = _source(codec="h264", width=640, height=480)
    s.open()
    s.configure()
    before = s._pipeline
    s.reopen()
    assert s._pipeline is not before


# ---- the decoder fallback -----------------------------------------------------------------
@needs_rtspsrc
@pytest.mark.parametrize("decoder", ["auto", "software"])
def test_a_hardware_decoder_that_shows_nothing_is_replaced_once(monkeypatch, caplog, decoder):
    s = _source(probe=False, codec="h264", decoder=decoder)
    monkeypatch.setattr(s, "_hw_decode_available", lambda: True)
    s._enc, s._depay = rtsp_mod.encoded_info("h264"), "rtph264depay"
    s._polls_bus = False
    clock = [1000.0]
    monkeypatch.setattr("cam_driver.sources.gstbase.time.monotonic_ns", lambda: int(clock[0] * SEC))

    def video(seconds, pictures=False):
        """True if the source asked to be reopened."""
        for _ in range(int(seconds)):
            clock[0] += 1
            s._note_data()
            s._last_raw_ns = int(clock[0] * SEC) if pictures else s._last_raw_ns
            if s.is_disconnected():
                return True
    s._started, s._start_ns = True, int(clock[0] * SEC)
    assert ("nvv4l2decoder" in s._pipeline_desc()) == (decoder == "auto")
    assert not video(20), "a 20 s keyframe interval is waited out"
    assert s.link_stats()["decode.no_picture_s"] == 20
    if decoder == "auto":
        assert video(10) and "nvv4l2decoder" not in s._pipeline_desc()
        s._start_ns = int(clock[0] * SEC)
    assert not video(120), "nothing left to change: a reopen would only interrupt the recording"
    assert caplog.text.count("no picture from the decoder") == 1
    assert not video(60, pictures=True) and s.link_stats()["decode.no_picture_s"] == 0
    s._raw_output_required = False
    assert not video(60) and "decode.no_picture_s" not in s.link_stats(), "not decoding at all"


# ---- frame order ----------------------------------------------------------------------------
def _order(s, frames):
    """Frames in the order of arrival, by their place in display order."""
    for f in frames:
        s._note_order(f * SEC // 25)
        s._frame_id += 1
    return s.link_stats()["video.b_frames"]


def test_b_frames_are_named_once(caplog, monkeypatch):
    s = _source(probe=False)
    monkeypatch.setattr(rtsp_mod.GstPipelineSource, "reopen", lambda self: None)
    assert not _order(s, range(50))
    s._note_order(Gst.CLOCK_TIME_NONE)
    assert _order(s, [52, 50, 51, 55, 53, 54]), "I B B P: known within two groups"
    assert _order(s, range(56, 400)) and caplog.text.count("sends B-frames") == 1
    s.reopen()
    assert not _order(s, range(50)), "a new connection is judged anew"
    assert _order(s, [52, 51, 50, 56, 54, 53, 55]) and caplog.text.count("sends B-frames") == 1


def test_a_timeline_that_steps_back_now_and_then_is_not_b_frames(caplog):
    s = _source(probe=False)
    for k in range(6):
        assert not _order(s, range(k * 150 - 3 * (k > 0), (k + 1) * 150)), "a resync: one step, then on"
    assert not _order(s, [900, 900, 900, 900, 901]), "a burst that shares one time"
    assert "B-frames" not in caplog.text


# ---- capture time ---------------------------------------------------------------------------
class _Camera:
    """Frames through _extract_capture, with a reference timestamp meta that runs at `rate` of real time
    and a sender report every 5 s."""

    def __init__(self, source, monkeypatch, rate, offset_s=0.0):
        self.s, self.rate, self.offset = source, rate, offset_s
        self.t = 0.0
        self.s._ntp_enabled = True
        monkeypatch.setattr(rtsp_mod.time, "monotonic_ns", lambda: int((1000 + self.t) * SEC))
        monkeypatch.setattr(rtsp_mod.time, "time_ns", lambda: int((1.8e9 + self.t) * SEC))

    def run(self, seconds, fps=25):
        out = []
        for _ in range(int(seconds * fps)):
            now = self.t
            if int(now / 5) != int((now - 1 / fps) / 5):
                self.s._clock.report(int((1.8e9 + self.offset + now) * SEC), int((1000 + now) * SEC))
            buf = Gst.Buffer.new_allocate(None, 4, None)
            buf.pts = int(now * self.rate * SEC)
            cam = int((1.8e9 + self.offset + now * self.rate) * SEC) + NTP_EPOCH_OFFSET_NS
            buf.add_reference_timestamp_meta(Gst.Caps.from_string("timestamp/x-ntp"), cam, Gst.CLOCK_TIME_NONE)
            ts, src = self.s._extract_capture(buf)
            out.append((None if ts is None else ts / SEC - 1.8e9 - now, src))
            self.t += 1 / fps
        return out


def _ordered(got, fps=25):
    """No stamp before the one in front of it, and none more than a tenth off the pace."""
    stamps = [i / fps + (err or 0.0) for i, (err, _src) in enumerate(got)]
    steps = [b - a for a, b in zip(stamps, stamps[1:])]
    return min(steps) >= 0.89 / fps and max(steps) <= 1.11 / fps


@pytest.mark.parametrize("offset", [-0.3, 0.3])
def test_an_honest_camera_clock_is_taken_over_without_a_step(monkeypatch, caplog, offset):
    s = _source()
    cam = _Camera(s, monkeypatch, 1.0, offset_s=offset)
    got = cam.run(60)
    first = next(i for i, (_err, src) in enumerate(got) if src is TimestampSource.RTP_NTP)
    assert all(err is None for err, _src in got[:5 * 25]), "arrival until the second report agrees with the first"
    assert 8 * 25 < first <= 13 * 25 + 2, "then 0.3 s at a tenth of real time"
    assert all(src is TimestampSource.RTP_NTP and abs(err - offset) < 0.001 for err, src in got[first:])
    assert _ordered(got)
    s._ntp_anchor = None
    s._clock.restart()                         # a reconnect
    assert {src for _err, src in cam.run(2)} == {TimestampSource.RTP_NTP}, "not learned again"
    assert s.active_timestamp_source == "rtp_ntp"
    assert abs(s.link_stats()["timestamp.clock_offset_s"] - offset) < 0.01
    assert "camera's clock is" not in caplog.text


def test_a_camera_that_is_not_on_the_hosts_time_gets_arrival_until_it_is(monkeypatch, caplog):
    s = _source()
    cam = _Camera(s, monkeypatch, 1.0, offset_s=7.0)
    got = cam.run(30)
    assert set(got) == {(None, TimestampSource.SYSTEM)}
    assert s.active_timestamp_source == "system" and abs(s.link_stats()["timestamp.clock_offset_s"] - 7.0) < 0.01
    assert caplog.text.count("camera's clock is +7.0 s") == 1
    cam.offset = 0.1                           # the camera reaches its NTP server
    got += cam.run(30)
    assert got[-1][1] is TimestampSource.RTP_NTP and s.active_timestamp_source == "rtp_ntp" and _ordered(got)


def test_a_camera_that_stamps_at_a_rate_it_does_not_deliver_gets_arrival_time(monkeypatch, caplog):
    s = _source()
    cam = _Camera(s, monkeypatch, 24.85 / 30)
    got = cam.run(30)
    assert set(got) == {(None, TimestampSource.SYSTEM)}, "no frame ever carried the wrong time"
    assert s.active_timestamp_source == "system"
    assert "were stamped in the camera's time" not in caplog.text
    assert caplog.text.count("against its own clock") == 1
    assert "timestamp.clock_offset_s" not in s.link_stats()
    s._ntp_anchor = None
    s._clock.restart()                         # a reconnect
    assert {src for _err, src in cam.run(10)} == {TimestampSource.SYSTEM}, "not learned again"


def test_a_small_rate_error_is_caught_later_and_its_stamps_are_owned_up_to(monkeypatch, caplog):
    s = _source()
    got = _Camera(s, monkeypatch, 0.98).run(60)
    wrong = [err for err, src in got if src is TimestampSource.RTP_NTP]
    assert wrong and max(abs(e) for e in wrong) < 0.7
    assert got[-1] == (None, TimestampSource.SYSTEM) and _ordered(got), "and back to arrival without a step"
    assert "were stamped in the camera's time" in caplog.text


def test_timestamps_ntp_takes_the_camera_at_its_word(monkeypatch):
    for rate, offset in ((24.85 / 30, 0.0), (1.0, 7.0)):
        s = _source(timestamps="ntp")
        assert {src for _e, src in _Camera(s, monkeypatch, rate, offset).run(30)} == {TimestampSource.RTP_NTP}
        assert s.active_timestamp_source == "rtp_ntp"


# ---- the bus watchdog ---------------------------------------------------------------------------
class _Bus:
    def __init__(self, *messages):
        self.messages = list(messages)

    def pop(self):
        return self.messages.pop(0) if self.messages else None


def _failing(monkeypatch, clock):
    s = _source()
    monkeypatch.setattr("cam_driver.sources.gstbase.time.monotonic_ns", lambda: int(clock[0] * SEC))
    err = Gst.Message.new_error(None, GLib.Error.new_literal(Gst.ResourceError.quark(), "Unauthorized",
                                                             Gst.ResourceError.NOT_AUTHORIZED), "gstrtspsrc.c: x\n401")

    class _P:
        def get_bus(self):
            return self.bus
    s._pipeline = _P()

    def attempt():
        s._pipeline.bus, s._failure, s._last_data_ns, s._started = _Bus(err), None, 0, True
        s._start_ns = int(clock[0] * SEC)
        t0 = clock[0]
        while not s.is_disconnected():
            clock[0] += 0.25
        return clock[0] - t0
    return s, attempt


def test_a_camera_that_refuses_at_once_is_retried_ever_more_slowly(monkeypatch, caplog):
    clock = [100.0]
    s, attempt = _failing(monkeypatch, clock)
    assert [attempt() for _ in range(6)] == [1.0, 2.0, 4.0, 8.0, 12.0, 12.0]
    assert "Unauthorized" in caplog.text
    s._failed_starts = 5000
    assert attempt() == 12.0, "a camera that has been off for days"
    s._note_data()
    assert attempt() == 1.0, "a frame starts it over"


def test_a_stream_that_ends_is_reopened_at_once_and_the_wall_clock_is_not_consulted(monkeypatch):
    clock = [100.0]
    s, _attempt = _failing(monkeypatch, clock)
    s._pipeline.bus, s._failure, s._started = _Bus(), None, True
    s._note_data()
    monkeypatch.setattr("cam_driver.sources.gstbase.time.time_ns", lambda: 10 ** 20)   # GNSS arrives
    assert not s.is_disconnected()
    s._pipeline.bus.messages.append(Gst.Message.new_eos(None))
    assert s.is_disconnected() and "closed" in s._failure


# ---- against a server ---------------------------------------------------------------------------
def _serves(*needs):
    try:
        gi.require_version("GstRtspServer", "1.0")
        from gi.repository import GstRtspServer  # noqa: F401
    except (ImportError, ValueError):
        return False
    return all(Gst.ElementFactory.find(e) for e in ("rtspsrc", *needs))


needs_server = pytest.mark.skipif(not _serves("rtpjpegpay", "jpegdec"), reason="no GstRtspServer")
needs_h264 = pytest.mark.skipif(not _serves("x264enc", "avdec_h264", "h264parse"), reason="no GstRtspServer/H.264")


@pytest.fixture
def serve():
    procs = []

    def start(*args, port=None):
        if port is None:
            with socket.create_server(("127.0.0.1", 0)) as s:
                port = s.getsockname()[1]
        p = subprocess.Popen([sys.executable, os.path.join(HERE, "..", "tools", "fake_rtsp_server.py"),
                              *map(str, args), "--port", str(port)], stdout=subprocess.PIPE, text=True)
        procs.append(p)
        assert "up" in p.stdout.readline()
        return port, p
    yield start
    for p in procs:
        p.kill()
        p.wait()


class _Run:
    """The source as the pipeline runs it, collecting what comes out."""

    def __init__(self, url, **kw):
        kw.setdefault("protocols", "tcp")
        kw.setdefault("latency_ms", 50)
        self.s = RtspSource(RtspConfig(url=url, **kw))
        self.raw, self.enc = [], []
        self.s.open()
        self.s.configure()
        self.start()

    def start(self):
        self.s.start(lambda st, b: self.raw.append((st, len(b))), lambda st, b, c: self.enc.append((st, b, c)))

    def wait(self, cond, timeout=10):
        end = time.monotonic() + timeout
        while not cond():
            assert time.monotonic() < end, f"raw={len(self.raw)} enc={len(self.enc)} {self.s._failure}"
            time.sleep(0.02)
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        self.s.stop()


@needs_h264
def test_h264_behind_a_login_and_an_audio_stream(serve):
    port, _ = serve(320, 240, 25, "--codec", "h264", "--audio", "--user", "bob", "--password", "p@ss/w")
    with _Run(f"rtsp://bob:p%40ss%2Fw@127.0.0.1:{port}/test") as r:
        r.wait(lambda: len(r.raw) >= 10 and len(r.enc) >= 10)
        assert r.s.geometry() == (0, 0, 320, 240) and r.raw[0][1] == 320 * 240 * 3 // 2
        assert r.enc[0][2].startswith("video/x-h264")
        ids = [st.frame_id for st, _b, _c in r.enc]
        assert ids == list(range(ids[0], ids[0] + len(ids)))
        stats = r.s.link_stats()
        assert stats["rtp.packets"] > 0 and stats["rtp.packets_lost"] == 0
        r.s.stop()
        assert r.s.link_stats()["rtp.packets"] >= stats["rtp.packets"], "kept across a reconnect"


@needs_h264
@pytest.mark.parametrize("b_frames", [False, True])
def test_a_camera_with_b_frames_is_noticed(serve, caplog, b_frames):
    port, _ = serve(320, 240, 25, "--codec", "h264", *["--bframes"] * b_frames)
    with _Run(f"rtsp://127.0.0.1:{port}/test") as r:
        r.wait(lambda: len(r.enc) >= 60 and len(r.raw) >= 10)
        assert r.s.link_stats()["video.b_frames"] is b_frames
    assert caplog.text.count("sends B-frames") == int(b_frames)


@needs_h264
def test_joining_between_keyframes_does_not_freeze_the_stream(serve):
    """The encoded branch must run while the decoder waits. It stopped after 27 frames, for good."""
    port, _ = serve(320, 240, 25, "--codec", "h264", "--gop", 200)
    url = f"rtsp://127.0.0.1:{port}/test"
    with _Run(url) as first:                        # keeps the server's encoder running
        first.wait(lambda: len(first.raw) >= 25)
        with _Run(url) as r:
            r.wait(lambda: len(r.enc) >= 75)
            assert not r.raw, "joined in the middle: nothing to show yet"
            r.wait(lambda: len(r.raw) >= 5)


@needs_server
def test_a_wrong_password_is_named(serve):
    port, _ = serve("--user", "bob", "--password", "right")
    with pytest.raises(ProbeError) as e:
        _probe_rtsp(f"rtsp://127.0.0.1:{port}/test", "tcp", user="bob", password="wrong")
    assert "nauthorized" in str(e.value) or "401" in str(e.value)


@needs_server
def test_a_server_that_goes_away_is_noticed_from_its_message_and_comes_back(serve):
    port, proc = serve(320, 240, 25)
    with _Run(f"rtsp://127.0.0.1:{port}/test", reconnect_timeout_s=30) as r:
        r.wait(lambda: len(r.enc) >= 5)
        proc.kill()
        r.wait(r.s.is_disconnected, timeout=5)      # not the 30 s of silence
        r.s.stop()
        with pytest.raises(ConnectionError):
            r.s.reopen()
        serve(320, 240, 25, port=port)
        r.s.reopen()
        n = len(r.enc)
        r.start()
        r.wait(lambda: len(r.enc) >= n + 5)


@needs_server
def test_a_wrong_frame_clock_is_caught_on_a_real_rtp_session(serve):
    """The server's sender reports are its own; only its frame times run slow (20 fps stamped as 40).
    GStreamer < 1.24 cannot read the camera's time at all: arrival time from the first frame on."""
    port, _ = serve(320, 240, 20, "--nominal-fps", 40)
    with _Run(f"rtsp://127.0.0.1:{port}/test") as r:
        r.wait(lambda: r.s.active_timestamp_source == "system", timeout=25)
        n = len(r.enc)
        r.wait(lambda: len(r.enc) >= n + 10)
        late = [st for st, _b, _c in r.enc[n + 1 if Gst.version()[:2] >= (1, 24) else 0:]]
        assert all(st.source is TimestampSource.SYSTEM and st.timestamp_ns == st.system_ns for st in late)
