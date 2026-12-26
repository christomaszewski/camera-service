"""The preview RTP timeline must follow wall time, not the replay's historical clock.

Run in the GStreamer dev container: python3 core-driver/tests/test_preview_clock.py.
Capture/recording timestamps are tested separately in test_pipeline_pts.py.
"""
import os
import sys
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cam_driver.pipeline import CapturePipeline, Gst

NS = 1_000_000_000
MS = 1_000_000


def test_gap_filled_by_held_frames_is_not_counted_twice():
    p = CapturePipeline(SimpleNamespace(), SimpleNamespace(finite=True))
    with patch("cam_driver.pipeline.time.monotonic", side_effect=[100, 101, 102, 102.01]):
        assert p._transport_pts(0, held=False) == 0
        assert p._transport_pts(0, held=True) == NS
        assert p._transport_pts(0, held=True) == 2 * NS
        # A new capture arrives after the two-second gap; old behavior added two seconds AGAIN.
        assert abs(p._transport_pts(2 * NS, held=False) - 2.01 * NS) < 2


def test_two_previews_with_different_capture_progress_use_the_same_elapsed_media_time():
    a = CapturePipeline(SimpleNamespace(), SimpleNamespace(finite=True))
    b = CapturePipeline(SimpleNamespace(), SimpleNamespace(finite=True))
    with patch("cam_driver.pipeline.time.monotonic", return_value=100):
        a._transport_pts(0, held=False)
        b._transport_pts(0, held=False)
    with patch("cam_driver.pipeline.time.monotonic", return_value=101):
        # Fast/slow playback changes CONTENT progression, not the RTP media clock's rate.
        assert a._transport_pts(4 * NS, held=False) == NS
        assert b._transport_pts(NS // 2, held=False) == NS
    with patch("cam_driver.pipeline.time.monotonic", return_value=102):
        assert a._transport_pts(4 * NS, held=True) == 2 * NS
        assert b._transport_pts(NS, held=False) == 2 * NS


def test_live_capture_preserves_its_original_transport_timing():
    p = CapturePipeline(SimpleNamespace(), SimpleNamespace(finite=False))
    with patch("cam_driver.pipeline.time.monotonic", side_effect=[100, 101]):
        assert p._transport_pts(0, held=False) == 0
        assert p._transport_pts(900_000_000, held=False) == 900_000_000


class _Clock:
    """The consumer pipeline, as far as _transport_pts looks at it."""

    def __init__(self, t):
        self.t = t

    def get_current_running_time(self):
        return self.t


def _publisher(finite=False):
    p = CapturePipeline(SimpleNamespace(), SimpleNamespace(finite=finite))
    p.pipeline = _Clock(0)

    def publish(pts, at):
        p.pipeline.t = at
        return p._transport_pts(pts, held=False)
    return publish


def test_a_source_that_opened_late_starts_at_the_pipelines_time_not_at_zero():
    # A unixfd consumer drops what is stamped before its own start: at 0 it saw nothing for 8 s.
    for finite in (False, True):
        assert _publisher(finite)(0, 8 * NS) == 8 * NS


def test_live_spacing_is_the_sources_and_never_ahead_of_the_clock():
    publish = _publisher()
    #      captured, published (ms) -> on the wire
    for pts, at, wire in ((0, 1000, 1000),
                          (40, 1050, 1040), (80, 1081, 1080),     # arrival jitter is not passed on
                          (120, 1110, 1110),                      # a frame that got here faster: follow it
                          (160, 1165, 1150), (200, 1190, 1190)):
        assert publish(pts * MS, at * MS) == wire * MS


def test_live_catches_up_with_the_clock_after_an_absorbed_outage():
    # _pts_for turns an outage of over a minute into one frame interval; late joiners must not wait it out.
    publish = _publisher()
    publish(0, NS)
    assert publish(40 * MS, 91 * NS) == 91 * NS
    assert publish(80 * MS, 91 * NS + 45 * MS) == 91 * NS + 40 * MS
    # a stalled process that then delivers its backlog in a burst: on time throughout, never back
    out = [publish((120 + 40 * i) * MS, 95 * NS + i * MS) for i in range(5)]
    assert out == [95 * NS + i * MS for i in range(5)]


def test_no_running_time_yet_is_not_a_time():
    assert _publisher()(0, Gst.CLOCK_TIME_NONE) == 0


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
