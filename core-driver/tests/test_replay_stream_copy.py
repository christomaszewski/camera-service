"""Replay of a STREAM-COPIED recording (what an RTSP or USB camera leaves on disk). Its reader has two
outputs, the recorded access units and decoded pictures. An H.264 decoder needs a keyframe and several AUs
before its first picture: most cases here used to stop for good within the first second
(docs/review-v1.13.0, SR-9 and SR-10), or to deliver pictures decoded without their reference. MJPEG
pictures came with other frames' stamps (SR-18).

Each picture is one flat grey that names its frame, so a wrong stamp or a broken reference shows.
"""
import json
import os
import time

import pytest

from coordination_fixture import Coordination
from test_replay_source import T0, _source
from gi.repository import GLib, Gst

from cam_driver.sources import replay

W, H, N = 64, 48, 90
pytestmark = pytest.mark.skipif(not (Gst.ElementFactory.find("x264enc") and Gst.ElementFactory.find("avdec_h264")),
                                reason="needs x264enc and avdec_h264")


def _grey(i):
    return 30 + 2 * i


def _record(run_dir, fps, gop=60, parts=1, codec="h264", burst=0):
    """N frames in `parts` files; a keyframe every `gop`. Returns the access units. MJPEG frames come a
    little irregularly, as from a real camera. The first `burst` frames come 0.1 ms apart."""
    base, interval, aus = run_dir / "cam", Gst.SECOND // fps, []
    times = [i * interval + (i * 7 % 5) * 2_000_000 * (codec == "mjpeg") for i in range(N)]
    times[:burst] = [i * 100_000 for i in range(burst)]
    encoder = "jpegenc ! image/jpeg" if codec == "mjpeg" else (
        f"x264enc bframes=0 key-int-max={gop} speed-preset=ultrafast bitrate=2000 option-string=scenecut=0 ! "
        f"h264parse ! video/x-h264,stream-format=avc,alignment=au")
    per_part = N // parts
    for part in range(parts):
        pipeline = Gst.parse_launch(
            f'appsrc name=src format=time caps="video/x-raw,format=I420,width={W},height={H},framerate={fps}/1" ! '
            f"{encoder} ! identity name=au signal-handoffs=true ! "
            f'matroskamux ! filesink location="{base}-{part:05d}.mkv"')
        pipeline.get_by_name("au").connect(
            "handoff", lambda _e, buf: aus.append(buf.extract_dup(0, buf.get_size())))
        src = pipeline.get_by_name("src")
        pipeline.set_state(Gst.State.PLAYING)
        for i in range(part * per_part, (part + 1) * per_part):
            buf = Gst.Buffer.new_wrapped(bytes([_grey(i)]) * (W * H) + bytes([128]) * (W * H // 2))
            buf.pts, buf.duration = times[i], interval
            assert src.emit("push-buffer", buf) == Gst.FlowReturn.OK
        src.emit("end-of-stream")
        msg = pipeline.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
        pipeline.set_state(Gst.State.NULL)
        assert msg is not None and msg.type == Gst.MessageType.EOS
    (run_dir / "cam.json").write_text(json.dumps({
        "pixel_format": "I420", "bits_per_pixel": 8, "width": W, "height": H, "timestamp_source": "system",
        "base_timestamp_ns": T0, "first_timestamp_ns": T0, "first_pts_ns": 0,
        "recording_encoder": "stream-copy", "session": {"frames_recorded": N, "segments": parts}}))
    rows = ["frame_id,pts_ns,timestamp_ns,source,chunk_ns,camera_ns,system_ns"]
    rows += [f"{i},{t},{T0 + t},system,,{T0 + t},{T0 + t}" for i, t in enumerate(times)]
    (run_dir / "cam.csv").write_text("\n".join(rows) + "\n")
    assert len(aus) == N
    return aus


def _spin(until, timeout_s=15.0):
    """Like test_replay_source._pump, but a reader that stopped is a result, not an exception."""
    context, deadline = GLib.MainContext.default(), time.monotonic() + timeout_s
    while not until() and time.monotonic() < deadline:
        while context.iteration(False):
            pass
        time.sleep(0.002)
    return until()


def _replay(run_dir, aus, want, *, slow_s=0.0, coordination=None, **playback):
    """Replay the window and check both outputs: exactly the frames `want`, in order, each one itself."""
    src = _source(run_dir, **playback)
    pictures, units = [], []

    def on_frame(stamp, data):
        time.sleep(slow_s)
        pictures.append((stamp.frame_id, bytes(data)[W * H // 2]))
    try:
        src.start(on_frame, lambda stamp, data, caps=None: units.append((stamp.frame_id, bytes(data))))
        if coordination is not None:
            coordination.release(lambda: _spin(lambda: False, 0.002))
        done = _spin(lambda: src.finished)
    finally:
        src.stop()
    assert done, f"stopped after {src._idx} AUs: {len(units)} recorded, {len(pictures)} shown"
    assert not src.finished_error
    assert units == [(i, aus[i]) for i in want]
    assert [i for i, _level in pictures] == list(want)
    wrong = [(i, got) for i, got in pictures if abs(got - _grey(i)) > 1]
    assert not wrong, f"pictures that are not the frame they are stamped as: {wrong[:5]}"


@pytest.mark.parametrize("buffer_frames", [False, True])
def test_replay_reports_the_colorimetry_of_the_recorded_stream(tmp_path, buffer_frames):
    _record(tmp_path, 25, codec="mjpeg")
    src, seen = _source(tmp_path), []
    try:
        src.start(lambda _stamp, _data: seen.append(src.colorimetry), lambda *_a, **_kw: None,
                  buffer_frames=buffer_frames)
        _spin(lambda: src.finished)
    finally:
        src.stop()
    assert seen and set(seen) == {"1:4:0:0"}


@pytest.fixture
def threads(monkeypatch):
    """As many frame threads as a big host has. The decoder shows nothing before it has an AU for each, and
    a 4-core CI runner would hide that."""
    real = replay.select_decoder

    def select(*args, **kwargs):
        decoder, conv = real(*args, **kwargs)
        return decoder.replace("avdec_h264", "avdec_h264 max-threads=12 thread-type=frame"), conv
    monkeypatch.setattr(replay, "select_decoder", select)
    monkeypatch.setattr(replay.ReplaySource, "_hw_decode_available", staticmethod(lambda: False))


@pytest.mark.parametrize("fps", [25, 5])
@pytest.mark.parametrize("window, want", [
    ({}, range(0, N)),
    ({"from_s": 1.0}, None),                             # between two keyframes
    ({"from_s": 1.0, "to_s": 2.0}, None),                # ... and ends with AUs still in the decoder
    ({"epoch_unix_ns": T0 + 1_000_000_000}, None),       # the bag starts after the camera did
])
def test_every_window_plays_exactly(tmp_path, threads, fps, window, want):
    if want is None:
        want = range(fps, 2 * fps if "to_s" in window else N)
    _replay(tmp_path, _record(tmp_path, fps), want, speed=0.0, **window)


def test_a_paced_low_rate_replay_starts(tmp_path, threads):
    _replay(tmp_path, _record(tmp_path, 5), range(N), speed=20.0)


@pytest.mark.parametrize("parts, window, want", [
    (1, {}, range(0, N)),
    (3, {"from_s": 7.0, "to_s": 13.0}, range(35, 65)),   # in one file, out in the next
])
def test_a_coordinated_low_rate_replay_becomes_ready(tmp_path, threads, parts, window, want):
    """The first AU is held until a picture is decoded: one second of 5 fps was too few AUs for one."""
    aus = _record(tmp_path, 5, parts=parts)
    coordination = Coordination(tmp_path / "control")
    with coordination.env:
        _replay(tmp_path, aus, want, coordination=coordination, speed=20.0,
                **{"epoch_unix_ns": T0, **window})


def test_a_slow_consumer_gets_every_picture_whole(tmp_path, threads):
    """It used to cost AUs in front of the decoder, and with them every picture up to the next keyframe."""
    _replay(tmp_path, _record(tmp_path, 25), range(N), speed=4.0, slow_s=0.02)


@pytest.mark.parametrize("codec", ["h264", "mjpeg"])
def test_frames_of_one_millisecond_keep_their_own_stamps(tmp_path, threads, codec):
    """The file's clock has whole milliseconds, so the frames of a burst share a PTS there."""
    aus, pictures, units = _record(tmp_path, 25, codec=codec, burst=6), [], []
    src = _source(tmp_path, speed=0.0)
    try:
        src.start(lambda stamp, data: pictures.append((stamp.frame_id, stamp.timestamp_ns, bytes(data)[W * H // 2])),
                  lambda stamp, data, caps=None: units.append((stamp.frame_id, bytes(data))))
        assert _spin(lambda: src.finished), (len(units), len(pictures))
    finally:
        src.stop()
    assert units == list(enumerate(aus))
    assert [i for i, _ts, _level in pictures] == list(range(N))
    assert [ts - T0 for _i, ts, _level in pictures[:6]] == [0, 100_000, 200_000, 300_000, 400_000, 500_000]
    assert all(abs(level - _grey(i)) <= 1 for i, _ts, level in pictures)


def test_no_data_flows_until_the_reader_is_playing(tmp_path, threads):
    """A sink that gets data while set_state(PLAYING) still runs can start by itself and hold the lock that
    set_state needs for as long as the callback takes: for ever, in a coordinated start."""
    _record(tmp_path, 25)
    src, early, got = _source(tmp_path, speed=0.0), [], []
    set_state = src._pipeline.set_state

    def slow_set_state(state):
        ret = set_state(state)
        if state == Gst.State.PLAYING:
            time.sleep(0.5)            # a loaded host, between two steps of the state change
            early.append((len(got), src._idx))
        return ret

    src._pipeline.set_state = slow_set_state
    try:
        src.start(lambda stamp, data: got.append(stamp), lambda stamp, data, caps=None: got.append(stamp))
        assert _spin(lambda: src.finished), len(got)
    finally:
        src.stop()
    assert early == [(0, 0)]
    assert len(got) == 2 * N


def test_a_loop_keeps_pictures_and_stamps_together(tmp_path, threads):
    aus, pictures, units = _record(tmp_path, 25), [], []
    src = _source(tmp_path, speed=8.0, loop=True)
    try:
        src.start(lambda stamp, data: pictures.append((stamp.frame_id, bytes(data)[W * H // 2])),
                  lambda stamp, data, caps=None: units.append((stamp.frame_id, bytes(data))))
        assert _spin(lambda: len(pictures) >= 2 * N + 5), (len(units), len(pictures))
    finally:
        src.stop()
    assert units[:2 * N] == [(i, aus[i]) for i in range(N)] * 2
    assert [i for i, _level in pictures[:2 * N]] == [*range(N)] * 2
    assert all(abs(level - _grey(i)) <= 1 for i, level in pictures)


@pytest.mark.parametrize("speed", [0.0, 2.0])
@pytest.mark.parametrize("coordinated", [False, True])
def test_mjpeg_pictures_carry_their_own_stamps(tmp_path, monkeypatch, speed, coordinated):
    monkeypatch.setattr(replay.ReplaySource, "_hw_decode_available", staticmethod(lambda: False))
    aus = _record(tmp_path, 25, codec="mjpeg")
    window = {"from_s": 1.0, "to_s": 2.0, "epoch_unix_ns": T0, "speed": speed}
    if not coordinated:
        return _replay(tmp_path, aus, range(25, 50), **window)
    coordination = Coordination(tmp_path / "control")
    with coordination.env:
        _replay(tmp_path, aus, range(25, 50), coordination=coordination, **window)


if __name__ == "__main__":
    raise SystemExit(pytest.main([os.path.abspath(__file__), "-q"]))
