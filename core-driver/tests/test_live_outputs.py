"""What a consumer gets from the live endpoints: rows laid out the way GStreamer expects them, and the
colorimetry of YUV frames. Both used to be lost: cameras send unpadded rows and the core passed them on, so
at 1626 pixels WebRTC showed a sheared picture; and nothing said whether a frame was BT.601 or BT.709, or
full or limited range, so the bridges guessed."""
import importlib.util
from pathlib import Path
import random
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
from gi.repository import Gst, GstVideo
import pytest

from cam_driver import transport
from cam_driver.config import parse_config
from cam_driver.formats import parse_pixel_format
from cam_driver.gst_frame import GstFrame
from cam_driver.pipeline import CapturePipeline
from cam_driver.sources import make_source
from cam_driver.sources.gstbase import GstPipelineSource
from cam_driver.timestamps import FrameStamp, TimestampSource
from cam_driver.video_layout import FrameLayout, colorimetry_numbers, colorimetry_text

Gst.init(None)
T0 = 1_788_000_000_000_000_000
UNIXFD = Gst.ElementFactory.find("unixfdsink") is not None
NAMES = [None, "bt601", "bt709", "smpte240m", "bt2020", "bt2100-pq", "1:4:0:0", "1:4:16:4", "2:4:7:1"]


class _Core:
    """A core with its live endpoints up, fed by hand, and one consumer of either."""

    def __init__(self, root, pixel_format, width, height, colorimetry=None, *, header=False, monkeypatch=None):
        if header and UNIXFD:       # the transport of a GStreamer without unixfd, on one that has it
            find = Gst.ElementFactory.find
            monkeypatch.setattr(Gst.ElementFactory, "find",
                                staticmethod(lambda name: None if name == "unixfdsink" else find(name)))
        self.source = SimpleNamespace(
            encoded_caps=None, encoded_parser=None, finite=False, delivered_frame_rate=25,
            active_timestamp_source="system", ptp_locked=False, tick_frequency_hz=0, colorimetry=colorimetry,
            geometry=lambda: (0, 0, width, height), pixel_format=lambda: pixel_format,
            take_discontinuity=lambda: False, stop=lambda: None, close=lambda: None)
        self.pipe = CapturePipeline(parse_config({
            "recording": {"enabled": False},
            "transport": {"plugin_endpoint": {"enabled": True, "socket_path": str(root / "frames")},
                          "raw_endpoint": {"enabled": True, "socket_path": str(root / "raw")}}}), self.source)
        self.pipe.build()
        self.pipe.pipeline.set_state(Gst.State.PLAYING)
        self.fid = 0

    def consume(self, chain, frame, accept=lambda sample: True):
        """Feed `frame` over and over until the consumer has a sample that `accept`s."""
        reader = Gst.parse_launch(chain + " ! appsink name=out sync=false drop=true max-buffers=1")
        reader.set_state(Gst.State.PLAYING)
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                ts = T0 + self.fid * 40_000_000
                self.pipe._on_frame(FrameStamp(self.fid, ts, TimestampSource.SYSTEM, ts, ts, None), frame)
                self.fid += 1
                sample = reader.get_by_name("out").emit("try-pull-sample", 40 * Gst.MSECOND)
                if sample is not None and accept(sample):
                    buf = sample.get_buffer()
                    return sample.get_caps().get_structure(0), buf.extract_dup(0, buf.get_size())
            raise AssertionError("the consumer got nothing")
        finally:
            reader.set_state(Gst.State.NULL)

    def close(self):
        self.pipe.pipeline.set_state(Gst.State.NULL)


@pytest.fixture
def core(tmp_path, monkeypatch):
    made = []

    def make(*args, **kw):
        made.append(_Core(tmp_path, *args, monkeypatch=monkeypatch, **kw))
        return made[-1]
    yield make
    for c in made:
        c.close()


def _frame(layout, seed=1):
    """One frame the way a camera sends it (no padding) where the format has such a layout."""
    return random.Random(seed).randbytes(layout.packed_size)


SHAPES = [("Mono8", 1626, 38), ("Mono16", 641, 38), ("BayerRG8", 1002, 38), ("RGB", 333, 20), ("I420", 854, 38),
          ("NV12", 854, 38), ("YUY2", 1366, 20), ("Mono8", 1624, 38)]


@pytest.mark.parametrize("as_buffer", [False, True], ids=["bytes", "gst-buffer"])
@pytest.mark.parametrize("pixel_format,width,height", SHAPES)
def test_a_header_consumer_gets_padded_rows(core, tmp_path, pixel_format, width, height, as_buffer):
    layout = FrameLayout(parse_pixel_format(pixel_format)[0], width, height)
    frame = _frame(layout)
    c = core(pixel_format, width, height, header=True)
    sent = GstFrame(Gst.Buffer.new_wrapped(frame)) if as_buffer else frame
    _caps, got = c.consume(f"shmsrc socket-path={tmp_path}/frames is-live=true ! {transport.CAPS}", sent)
    assert transport.unpack_header(got).colorimetry == transport.NO_COLORIMETRY
    pixels = got[transport.HEADER_SIZE:]
    assert len(pixels) == layout.size and layout.pack(pixels) == frame


if UNIXFD:
    @pytest.mark.parametrize("pixel_format,width,height", SHAPES)
    def test_a_unixfd_consumer_gets_padded_rows(core, tmp_path, pixel_format, width, height):
        layout = FrameLayout(parse_pixel_format(pixel_format)[0], width, height)
        frame = _frame(layout)
        caps, got = core(pixel_format, width, height).consume(f"unixfdsrc socket-path={tmp_path}/unixfd", frame)
        assert len(got) == layout.size and layout.pack(got) == frame
        assert caps.get_string("colorimetry") is None

    @pytest.mark.parametrize("colorimetry", ["bt709", "1:4:0:0"])
    def test_a_unixfd_consumer_is_told_the_colorimetry_from_the_first_frame(core, tmp_path, colorimetry):
        frame = _frame(FrameLayout("I420", 64, 48))
        caps, _got = core("I420", 64, 48, colorimetry).consume(f"unixfdsrc socket-path={tmp_path}/unixfd", frame)
        assert caps.get_string("colorimetry") == colorimetry


def test_the_raw_endpoint_carries_padded_rows_too(core, tmp_path):
    # Its consumer pins the caps by hand and any GStreamer element will take the rows to be padded.
    layout = FrameLayout("GRAY8", 1626, 38)
    frame = _frame(layout)
    _caps, got = core("Mono8", 1626, 38).consume(
        f"shmsrc socket-path={tmp_path}/raw is-live=true ! video/x-raw,format=GRAY8,width=1626,height=38,"
        f"framerate=25/1 ! videoconvert ! video/x-raw,format=RGB", frame)
    grey = FrameLayout("RGB", 1626, 38).pack(got)[::3]
    assert max(abs(a - b) for a, b in zip(grey, frame)) <= 1


def test_the_header_carries_the_colorimetry_and_follows_a_change(core, tmp_path):
    frame = _frame(FrameLayout("I420", 64, 48))
    c = core("I420", 64, 48, "1:4:0:0", header=True)
    chain = f"shmsrc socket-path={tmp_path}/frames is-live=true ! {transport.CAPS}"
    header = transport.unpack_header(c.consume(chain, frame)[1])
    assert colorimetry_text(header.colorimetry) == "1:4:0:0"
    c.source.colorimetry = "bt709"        # the camera came back with another decoder, or other settings
    header = transport.unpack_header(c.consume(chain, frame)[1])
    assert colorimetry_text(header.colorimetry) == "bt709"


def test_only_yuv_is_labelled(core, tmp_path):
    c = core("Mono8", 64, 48, "bt709", header=True)
    _caps, got = c.consume(f"shmsrc socket-path={tmp_path}/frames is-live=true ! {transport.CAPS}", b"\x40" * (64 * 48))
    assert transport.unpack_header(got).colorimetry == transport.NO_COLORIMETRY


@pytest.mark.parametrize("fmt", ["GRAY8", "GRAY16_LE", "RGB", "RGBA", "I420", "YV12", "NV12", "NV24", "YUY2", "UYVY"])
@pytest.mark.parametrize("width,height", [(64, 48), (854, 6), (642, 6)])
def test_padding_a_frame_and_gstreamer_agree(fmt, width, height):
    layout = FrameLayout(fmt, width, height)
    frame = _frame(layout)
    padded = layout.pad(frame)
    assert len(padded) == layout.size and layout.pack(padded) == frame
    assert layout.pad(padded) is padded, "no copy of a frame that needs nothing"


@pytest.mark.parametrize("name", NAMES)
def test_every_colorimetry_survives_the_header(name):
    header = transport.FrameHeader(1, 2, 8, 8, "I420", colorimetry=colorimetry_numbers(name))
    assert colorimetry_text(transport.unpack_header(header.pack()).colorimetry) == name


def test_the_webrtc_bridge_spells_colorimetry_as_gstreamer_does():
    # It reads the header without GStreamer, from a table of its own.
    path = Path(__file__).resolve().parents[2] / "plugins/webrtc-bridge/tools/header_transport.py"
    if not path.exists():
        return                             # core-driver/ on its own
    spec = importlib.util.spec_from_file_location("header_transport", path)
    bridge = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = bridge
    spec.loader.exec_module(bridge)
    for name in NAMES:
        field = transport.pack_colorimetry(colorimetry_numbers(name))
        assert bridge.colorimetry_text(field) == name


@pytest.mark.parametrize("framing", ["header"] + ["unixfd"] * UNIXFD)
def test_another_core_reading_the_endpoint_gets_the_same_frame_and_colorimetry(core, tmp_path, framing):
    layout = FrameLayout("I420", 854, 38)
    frame = _frame(layout)
    c = core("I420", 854, 38, "1:4:0:0", header=framing == "header")
    socket = tmp_path / ("frames" if framing == "header" else "unixfd")
    source, seen = make_source(parse_config({
        "camera": {"type": "shm"}, "shm": {"framing": framing, "socket_path": str(socket), "pixel_format": "I420",
                                           "width": 854, "height": 38, "frame_rate": 25}})), []
    source.open()
    source.configure()
    source.start(lambda _stamp, data: seen.append((layout.pack(bytes(data)), source.colorimetry)))
    try:
        for fid in range(200):
            if seen:
                break
            ts = T0 + fid * 40_000_000
            c.pipe._on_frame(FrameStamp(fid, ts, TimestampSource.SYSTEM, ts, ts, None), frame)
            time.sleep(0.04)
    finally:
        source.stop()
    assert seen and seen[0] == (frame, "1:4:0:0")


class _Decoding(GstPipelineSource):
    """A camera whose video is `encode`d and decoded again, as the RTSP and USB sources do it."""

    def __init__(self, colorimetry, encode):
        super().__init__()
        label = f",colorimetry=(string){colorimetry}" if colorimetry else ""
        self._chain = (f'videotestsrc num-buffers=8 ! capsfilter caps="video/x-raw,format=I420,width=64,height=48'
                       f'{label}" ! {encode} ! videoconvert ! video/x-raw,format=I420,width=64,height=48 ! '
                       f"appsink name=rawsink emit-signals=true sync=false")

    def _pipeline_desc(self):
        return self._chain

    def geometry(self):
        return 0, 0, 64, 48

    def pixel_format(self):
        return "I420"


@pytest.mark.parametrize("sent,encode,expected", [
    ("bt709", "x264enc bframes=0 tune=zerolatency ! h264parse ! avdec_h264", "bt709"),
    ("bt601", "x264enc bframes=0 tune=zerolatency ! h264parse ! avdec_h264", "bt601"),
    ("bt709", "jpegenc ! jpegdec", "1:4:0:0"),      # JPEG is always full-range BT.601
])
def test_a_source_reports_what_the_decoder_read_in_the_stream(sent, encode, expected):
    source, seen = _Decoding(sent, encode), []
    source.open()
    source.configure()
    assert source.colorimetry is None
    source.start(lambda _stamp, _data: seen.append(source.colorimetry))
    try:
        deadline = time.monotonic() + 10
        while not seen and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        source.stop()
    assert seen and set(seen) == {expected}, "known before the first frame is handed over"


def test_the_simulated_mjpeg_camera_sends_full_range_pictures():
    # as a real one does; it used to send limited-range pixels in a JPEG, whose colours no consumer gets right
    source, seen = make_source(parse_config({
        "camera": {"type": "usb"}, "usb": {"fake": True, "pixel_format": "MJPEG", "width": 64, "height": 48}})), []
    source.open()
    source.configure()
    source.start(lambda _stamp, data: seen.append((bytes(data), source.colorimetry)), lambda *_a: None)
    try:
        deadline = time.monotonic() + 10
        while not seen and time.monotonic() < deadline:
            time.sleep(0.02)
    finally:
        source.stop()
    frame, colorimetry = seen[0]
    white, blue = frame[10 * 64 + 4], frame[10 * 64 + 59]
    assert colorimetry == "1:4:0:0" and white >= 250 and blue <= 34      # limited range: 235 and 41
