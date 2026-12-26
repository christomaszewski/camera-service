"""Frames whose rows are not a multiple of 4 bytes, through the real recorder and back out of replay.

GStreamer assumes padded rows, cameras send none, and the recorder used to write blank or undecodable
video for such a frame while reporting it as recorded. Random pixels: any shift or loss shows."""
from pathlib import Path
import os
import random
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst
import pytest

from cam_driver.config import parse_config
from cam_driver.formats import parse_pixel_format
from cam_driver.gst_frame import GstFrame
from cam_driver.pipeline import CapturePipeline
from cam_driver.timestamps import FrameStamp, TimestampSource
from cam_driver.video_layout import FrameLayout
from test_replay_source import _pump, _source

T0, IV, COUNT = 1_788_000_000_000_000_000, 40_000_000, 8
Gst.init(None)


def _frames(size, count=COUNT):
    return [random.Random(i).randbytes(size) for i in range(count)]


def _pad(layout, data):
    """The same frame the way a GStreamer source delivers it."""
    if layout._packed is None:
        return data
    out = bytearray(layout.size)
    strides, offsets, size = layout._packed
    for i, (row, start) in enumerate(zip(strides, offsets)):
        end = offsets[i + 1] if i + 1 < len(offsets) else size
        for n, at in enumerate(range(start, end, row)):
            to = layout._offsets[i] + n * layout._strides[i]
            out[to:to + row] = data[at:at + row]
    return bytes(out)


def _pipe(root, pixel_format, width, height, recording, sink="appsink name=preview sync=false"):
    source = SimpleNamespace(encoded_caps=None, encoded_parser=None, finite=False, delivered_frame_rate=25,
                             active_timestamp_source="system", ptp_locked=False, tick_frequency_hz=0,
                             geometry=lambda: (0, 0, width, height), pixel_format=lambda: pixel_format,
                             take_discontinuity=lambda: False, stop=lambda: None, close=lambda: None)
    cfg = parse_config({"recording": {"output_dir": str(root), **recording},
                        "preview": {"enabled": True, "sink": sink},
                        "transport": {"plugin_endpoint": {"enabled": False}, "raw_endpoint": {"enabled": False}}})
    pipe = CapturePipeline(cfg, source)
    pipe.build()
    pipe.pipeline.set_state(Gst.State.PLAYING)
    return pipe


def _feed(pipe, frames):
    for fid, data in enumerate(frames):
        ts = T0 + fid * IV
        pipe._on_frame(FrameStamp(fid, ts, TimestampSource.SYSTEM, ts, ts, None), data)


def _shown(pipe):
    out = []
    while (sample := pipe.pipeline.get_by_name("preview").emit("try-pull-sample", Gst.SECOND // 2)):
        out.append(sample.get_buffer().extract_dup(0, sample.get_buffer().get_size()))
    return out


def _record(root, pixel_format, width, height, frames, **recording):
    pipe = _pipe(root, pixel_format, width, height, recording)
    try:
        assert pipe.activate()["ok"]
        warned = pipe._session
        _feed(pipe, frames)
        result = pipe.deactivate()
        assert "error" not in result and result["session"]["frames"] == len(frames), result
        assert warned.warnings == 0 and pipe.drops.enqueue_failures == 0
        return pipe._rec_enc
    finally:
        pipe.pipeline.set_state(Gst.State.NULL)


def _replayed(root, layout):
    src, got = _source(root), []
    try:
        src.start(lambda _stamp, data: got.append(layout.pack(bytes(data))))
        _pump(lambda: src.finished)
        assert not src.finished_error
    finally:
        src.stop()
    return got


@pytest.mark.parametrize("pixel_format,width,height,recording,encoder", [
    ("Mono8", 1626, 38, {"encoder": "ffv1"}, "ffv1"),
    ("Mono8", 1626, 38, {"encoder": "x265-lossless"}, "x265-lossless"),
    ("Mono8", 659, 39, {"encoder": "ffv1"}, "ffv1"),
    ("Mono8", 659, 39, {"encoder": "x265-lossless"}, "ffv1"),             # x265 cannot code an odd size
    ("BayerGB8", 1626, 38, {"encoder": "ffv1", "bayer_tile": "plain"}, "ffv1"),
    ("Mono12", 641, 38, {"encoder": "ffv1"}, "ffv1"),
    ("GRAY16_BE", 641, 38, {"encoder": "ffv1"}, "ffv1"),
    ("Mono16", 642, 38, {"encoder": "x265-lossless", "gray16_split": "on"}, "x265-lossless"),
    ("RGB", 1001, 38, {"encoder": "ffv1"}, "ffv1"),
    ("I420", 854, 38, {"encoder": "ffv1"}, "ffv1"),
    ("Mono8", 1624, 38, {"encoder": "ffv1"}, "ffv1"),                     # the control: no padding needed
])
@pytest.mark.parametrize("delivered", ["unpadded", "padded", "gst-buffer"])
def test_every_width_records_what_the_camera_sent(tmp_path, pixel_format, width, height, recording, encoder,
                                                  delivered):
    layout = FrameLayout(parse_pixel_format(pixel_format)[0], width, height)
    frames = _frames(layout.packed_size)
    sent = [_pad(layout, f) for f in frames] if delivered == "padded" else frames
    if delivered == "gst-buffer":
        sent = [GstFrame(Gst.Buffer.new_wrapped(f)) for f in frames]
    assert _record(tmp_path, pixel_format, width, height, sent, **recording) == encoder
    assert _replayed(tmp_path, layout) == frames


def test_the_preview_converts_the_picture_not_a_blank(tmp_path):
    # Converting is what goes wrong: an element that only passes the frame on never looks at its rows.
    pipe = _pipe(tmp_path, "Mono8", 1626, 38, {}, sink="video/x-raw,format=RGB ! appsink name=preview sync=false")
    try:
        _feed(pipe, _frames(1626 * 38, 3))
        shown = _shown(pipe)
    finally:
        pipe.pipeline.set_state(Gst.State.NULL)
    assert len(shown) == 3 and all(len(set(picture)) > 100 for picture in shown)


def test_a_frame_with_bytes_missing_is_dropped_and_counted_not_recorded(tmp_path, caplog):
    layout = FrameLayout("GRAY8", 1626, 38)
    good = _frames(layout.packed_size)
    pipe = _pipe(tmp_path, "Mono8", 1626, 38, {"encoder": "ffv1"})
    try:
        assert pipe.activate()["ok"]
        _feed(pipe, [good[0], good[1][:-1], good[2][:1626], good[3]])
        result = pipe.deactivate()
    finally:
        pipe.pipeline.set_state(Gst.State.NULL)
    assert result["session"]["frames"] == 2 and pipe.drops.enqueue_failures == 2
    assert pipe.drops.frames_missing == 0, "they were delivered; the link lost nothing"
    assert "delivered 61787 bytes for a GRAY8 1626x38 frame of 61788" in caplog.text
    assert _replayed(tmp_path, layout) == [good[0], good[3]]


@pytest.mark.parametrize("name", ["RGB8", "Mono12Packed", "BayerRG10p"])
def test_a_camera_left_in_a_format_nothing_here_carries_does_not_start(tmp_path, name):
    with pytest.raises(ValueError, match=name):
        _pipe(tmp_path, name, 64, 48, {})


@pytest.mark.parametrize("wanted,actual,size", [("Mono8", "Mono12", 2 * 64 * 48), ("Mono16", "Mono8", 64 * 48),
                                                ("Mono14", "Mono14", 2 * 64 * 48)])
def test_gige_frames_are_cut_to_the_format_the_camera_is_in(wanted, actual, size):
    # The camera may refuse the configured format; what it sends is what it is set to.
    from cam_driver.config import GigeConfig
    from cam_driver.sources.gige import GigeSource
    source = GigeSource(GigeConfig(pixel_format=wanted))
    source.camera = SimpleNamespace(sensor_geometry=lambda: (0, 0, 64, 48), pixel_format_string=lambda: actual)
    assert source._compute_image_size() == size


@pytest.mark.parametrize("fmt", ["GRAY8", "GRAY16_LE", "RGB", "RGBA", "I420", "YV12", "NV12", "NV24", "YUY2", "UYVY"])
@pytest.mark.parametrize("width,height", [(64, 48), (854, 6), (1366, 6), (1001, 5), (642, 6)])
def test_layout_agrees_with_gstreamer_and_packs_both_ways(fmt, width, height):
    layout = FrameLayout(fmt, width, height)
    assert layout.packed_size <= layout.size
    data = os.urandom(layout.packed_size)
    padded = _pad(layout, data)
    assert layout.pack(data) == data and layout.pack(padded) == data
    assert layout.accepts(len(data)) and layout.accepts(layout.size) and layout.accepts(layout.size + 4096)
    assert not layout.accepts(layout.packed_size - 1)
    if layout.packed_size + 1 < layout.size:
        assert not layout.accepts(layout.packed_size + 1), "neither shape"


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q"]))
