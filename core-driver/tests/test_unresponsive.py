"""A disk, or a consumer, that stops answering must not hold up the stop or the other consumers.

The disk is played by calls that block until the test lets them go. That is what a write to a hung
disk looks like from here: a thread that stays inside a call nobody can cancel."""
import json
import socket
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gi
gi.require_version("Gst", "1.0")
from gi.repository import Gst
import pytest

from cam_driver import bounded, consumers, pipeline, session, sidecar
from test_recording_resilience import H, W, live   # noqa: F401 -- live is a fixture
from test_replay_source import _pump


@pytest.fixture
def disk(monkeypatch):
    """disk.hang(...) makes that part of the recorder block; every test ends with the disk answering."""
    for module, name, value in ((session, "SESSION_DRAIN_S", .2), (pipeline, "SESSION_DRAIN_S", .2),
                                (session, "SESSION_CLOSE_S", .8), (session, "SESSION_BEGIN_CLOSE_S", .4),
                                (pipeline, "_PIPELINE_NULL_S", .5), (pipeline, "_STUCK_SOURCE_S", .3)):
        monkeypatch.setattr(module, name, value)
    monkeypatch.setattr(bounded, "_overdue", [])
    answers, reached = threading.Event(), threading.Event()

    class Disk:
        def wait(self, *_):
            reached.set()
            answers.wait(20)

        def hang_the_muxer(self, pipe):
            pad = pipe._session._pipeline.get_by_name("rec_q").get_static_pad("src")
            pad.add_probe(Gst.PadProbeType.BUFFER, lambda *_: (self.wait(), Gst.PadProbeReturn.OK)[1])

        def hang_the_json(self):
            real = sidecar.os.fsync
            monkeypatch.setattr(sidecar.os, "fsync", lambda fd: (self.wait(), real(fd))[1])

        def hang_the_header(self):
            real = sidecar.SidecarWriter.write_header
            monkeypatch.setattr(sidecar.SidecarWriter, "write_header",
                                lambda w, header: (self.wait(), real(w, header))[1])

    d = Disk()
    d.answers, d.reached = answers, reached
    yield d
    answers.set()


def _timed(fn):
    started = time.monotonic()
    result = fn()
    return result, time.monotonic() - started


@pytest.mark.parametrize("where", ["muxer", "json"])
def test_closing_on_a_hung_disk_gives_up_and_finishes_when_the_disk_answers(live, disk, where):
    pipe = live.pipe
    assert pipe.activate()["ok"]
    sess = pipe._session
    _pump(lambda: sess.frames >= 5, timeout_s=5)
    if where == "muxer":
        disk.hang_the_muxer(pipe)
        assert disk.reached.wait(3)
    else:
        disk.hang_the_json()
    result, took = _timed(pipe.deactivate)
    assert disk.reached.is_set() and took < 2, f"the close took {took:.1f}s"
    assert result["state"] == "inactive" and "not responding" in result["error"]
    assert result["session"]["truncated"] is True and result["session"]["frames"] == sess.frames

    seen = len(live.streamed)
    _pump(lambda: len(live.streamed) > seen + 5, timeout_s=3)      # consumers never noticed
    refused = pipe.activate()
    assert not refused["ok"] and "still being closed" in refused["error"]
    assert bounded.overdue(), "main.py leaves without waiting for it"

    disk.answers.set()
    _pump(lambda: not bounded.overdue(), timeout_s=5)
    attested = json.loads(Path(sess.sidecar.json_path).read_text())
    assert attested["session"]["frames_recorded"] == sess.frames and attested["base_timestamp_ns"]
    assert pipe.activate()["ok"], "recording works again"
    _pump(lambda: pipe._session.frames >= 3, timeout_s=5)
    assert "error" not in pipe.deactivate()


@pytest.mark.parametrize("where,given_up_before", [("muxer", False), ("header", False), ("header", True)])
def test_a_hung_disk_does_not_keep_the_service_from_stopping_and_releasing_the_camera(live, disk, where,
                                                                                      given_up_before):
    pipe, closed = live.pipe, []
    pipe.source.close = lambda: closed.append(True)
    if where == "header":        # the FEED thread hangs, holding the session lock
        disk.hang_the_header()
        stop = pipe.source.stop
        pipe.source.stop = lambda: (stop(), disk.answers.wait(20))   # a source joins its feed thread
    assert pipe.activate()["ok"]
    if where == "muxer":
        disk.hang_the_muxer(pipe)
    assert disk.reached.wait(3)
    if where == "header" and given_up_before:
        assert "not responding" in pipe.deactivate()["error"]
    _, took = _timed(lambda: (pipe.request_stop(), pipe.shutdown()))
    assert took < 4, f"the stop took {took:.1f}s"
    assert closed == [True] and bounded.overdue()
    assert "not responding" in pipe.get_state()["last_result"]["error"]


def test_a_sink_that_does_not_stop_does_not_keep_the_camera(live, disk):
    pipe, closed = live.pipe, []
    pipe.source.close = lambda: closed.append(True)
    pad = pipe.pipeline.get_by_name("preview").get_static_pad("sink")
    pad.add_probe(Gst.PadProbeType.BUFFER, lambda *_: (disk.wait(), Gst.PadProbeReturn.OK)[1])
    assert disk.reached.wait(3)
    pipe.request_stop()
    _, took = _timed(pipe.shutdown)
    assert took < 2 and closed == [True] and bounded.overdue() == ["stopping the main pipeline"]


def test_a_consumer_that_never_reads_costs_the_others_a_pause_not_the_stream(live, monkeypatch):
    # Without the guard: unixfdsink blocks in send() for good and the pipeline cannot be stopped;
    # shmsink runs out of shared memory. In both the other consumers get nothing until a restart.
    monkeypatch.setattr(consumers, "SILENT_S", .5)
    monkeypatch.setattr(consumers, "CONFIRM_S", .2)
    pipe = live.pipe
    silent = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        silent.connect(pipe._consumers._path)
        _pump(lambda: pipe._consumers.disconnected == 1, timeout_s=15)
        assert pipe.drops.publish_drops > 0, "what was held back is accounted for"
        seen = len(live.streamed)
        _pump(lambda: len(live.streamed) > seen + 50, timeout_s=5)
    finally:
        silent.close()
    pipe.request_stop()
    _, took = _timed(pipe.shutdown)
    assert took < 2


def test_bounded_calls_return_raise_or_are_listed(disk):
    done = bounded.Call(lambda: 7, "quick")
    assert done.wait(5) and done.result == 7 and not done.running
    with pytest.raises(ValueError):
        bounded.run(lambda: int("x"), 5, "raising")
    assert bounded.overdue() == []
    assert bounded.run(disk.wait, .05, "a slow one") is False and bounded.overdue() == ["a slow one"]
    threading.Timer(.1, disk.answers.set).start()
    assert bounded.overdue(until=time.monotonic() + 5) == [], "it may still make it"
