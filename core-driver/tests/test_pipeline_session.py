"""Tests for CapturePipeline's recording-session mechanism: activate / deactivate / get_state, the
feeders' interaction with an open session (raw, CFA-tiled, stream-copy), the recorder-error path,
and the shutdown ordering that finalizes an open session inside the core's stop budget.

The session itself is a stub (test_session.py covers the real one); the main pipeline's appsrcs are
fakes. pipeline.py imports gi at module scope, so this SKIPs on a bare host. No GStreamer objects are
built -- the buffer constructor is monkeypatched.

Run: python3 core-driver/tests/test_pipeline_session.py
"""
import os
import sys
import tempfile
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

try:
    import cam_driver.pipeline as pipeline_mod
    from cam_driver.lifecycle import ACTIVE, DEACTIVATING, INACTIVE
    from cam_driver.pipeline import CapturePipeline, _RECONNECT_JOIN_S
    from cam_driver.session import SESSION_DRAIN_S, PushResult
    from cam_driver.timestamps import FrameStamp, TimestampSource
    from gi.repository import GLib, Gst
except (ImportError, ValueError) as e:   # no gi/GStreamer on this host
    if "pytest" in sys.modules:
        import pytest
        pytest.skip(f"pipeline needs gi/GStreamer: {e}", allow_module_level=True)
    print(f"SKIP: {e}")
    sys.exit(0)

_real_new_buffer = pipeline_mod._new_buffer


def setup_function():
    pipeline_mod._new_buffer = lambda payload, pts, fid: ("buf", payload, pts, fid)


def teardown_function():
    pipeline_mod._new_buffer = _real_new_buffer

INTERVAL = 1_000_000_000 // 30


class _Source:
    encoded_caps = None
    encoded_parser = None
    active_timestamp_source = "system"
    ptp_locked = False
    tick_frequency_hz = 0
    reconnect_enabled = False
    # a LIVE source, as far as the pipeline's playback hooks are concerned (sources/base.py):
    # never finishes, so the watchdog's EOF path and block=true feed props stay off
    finite = False
    finished = False
    finished_error = False

    def __init__(self, events):
        self.events = events

    def geometry(self):
        return (0, 0, 8, 8)

    def pixel_format(self):
        return "Mono8"

    def start(self, _on_frame, _on_encoded=None):
        self.events.append("source-start")

    def stop(self):
        self.events.append("source-stop")

    def close(self):
        self.events.append("source-close")

    def is_disconnected(self):
        return False

    discontinuity = False

    def take_discontinuity(self):
        r, self.discontinuity = self.discontinuity, False
        return r


class _Appsrc:
    def __init__(self, events, name):
        self.events, self.name = events, name
        self.pushed = []

    def get_property(self, k):
        return 0

    def emit(self, sig, *args):
        if sig == "push-buffer":
            self.pushed.append(args[0])
            return Gst.FlowReturn.OK
        if sig == "end-of-stream":
            self.events.append(f"eos:{self.name}")
            return Gst.FlowReturn.OK
        raise AssertionError(sig)


class _FakeSession:
    def __init__(self, index, prefix, output_dir, description, *, header_factory, encoded, on_error,
                 on_fragment=None, **_kw):
        self.index, self.prefix, self.output_dir, self.description = index, prefix, output_dir, description
        self.header_factory, self.encoded, self.on_error = header_factory, encoded, on_error
        self.on_fragment = on_fragment
        self.path_base = os.path.join(output_dir, prefix)
        self.pipe = None                    # set by the factory
        self.events = None
        self.pushes = []
        self.start_calls = []
        self.finish_calls = []
        self.begin_calls = 0
        self.session_at_begin = "unset"
        self.result = PushResult.OK
        self.error = None
        self.fail_start = False
        self.resyncs = 0

    def start(self, drops):
        self.start_calls.append(dict(drops))
        if self.fail_start:
            raise RuntimeError("no encoder")

    def push(self, payload, pts, stamp, caps_str=None):
        self.pushes.append((payload, pts, stamp.frame_id, caps_str))
        return self.result

    def begin_close(self):
        if self.begin_calls:      # idempotent, like the real one
            return
        self.begin_calls += 1
        self.session_at_begin = self.pipe._session
        self.events.append(f"begin:{self.index}")

    def finish_close(self, timeout, drops):
        self.finish_calls.append((timeout, dict(drops)))
        self.events.append(f"finish:{self.index}")
        return {"index": self.index, "prefix": self.prefix, "output_dir": self.output_dir,
                "started_unix_s": 0.0, "frames": len(self.pushes), "segments": 1, "truncated": False,
                "error": self.error, "skipped_awaiting_keyframe": 0, "csv": "", "json": "", "files": []}

    def describe(self, final=False):
        return {"index": self.index, "prefix": self.prefix, "frames": len(self.pushes), "segments": 0,
                "error": self.error, "skipped_awaiting_keyframe": 0, "output_dir": self.output_dir,
                "started_unix_s": 0.0}


class _MainBus:
    def add_signal_watch(self):
        pass

    def connect(self, _sig, _fn):
        pass


class _MainPipeline:
    def __init__(self, events):
        self.events = events

    def get_bus(self):
        return _MainBus()

    def set_state(self, st):
        self.events.append(f"main:{st.value_nick}")
        return Gst.StateChangeReturn.SUCCESS


def _pipe(tmp, stream_copy=False, enabled=True):
    events = []
    source = _Source(events)
    if stream_copy:
        source.encoded_caps, source.encoded_parser = "image/jpeg", "jpegparse"
    cfg = SimpleNamespace(
        camera=SimpleNamespace(frame_rate=30.0, reconnect_backoff_s=0.001, reconnect_backoff_max_s=0.002),
        recording=SimpleNamespace(enabled=enabled, output_dir=tmp, name_prefix="fake", bayer_pattern=None,
                                  segment_seconds=2),
        transport=SimpleNamespace(plugin_endpoint=SimpleNamespace(max_rate_hz=0.0)))
    p = CapturePipeline(cfg, source)
    p._recorder_desc = lambda rcfg, bits, loc, fps, color, parser: (
        f"queue ! fakesink name=rec_sink location={loc}", "stream-copy" if parser else "ffv1")
    p._session_desc_probe = "probe"
    p._raw_caps = "video/x-raw,format=GRAY8,width=8,height=8,framerate=30/1"
    p._image_size = 64
    p._fps = 30.0
    p._frame_interval_ns = INTERVAL
    p._stream_copy = stream_copy
    p._enc_parser = source.encoded_parser
    p.appsrc = _Appsrc(events, "camsrc")
    created = []

    def factory(*a, **k):
        s = _FakeSession(*a, **k)
        s.pipe, s.events = p, events
        created.append(s)
        return s

    p._session_factory = factory
    return p, created, events


def _stamp(fid, ts):
    return FrameStamp(frame_id=fid, timestamp_ns=ts, source=TimestampSource.SYSTEM,
                      system_ns=ts, camera_ns=ts, chunk_ns=None)


def test_activate_opens_a_session_with_a_fresh_prefix():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.drops.observe_frame(1)
        r = p.activate()
        assert r["ok"] and r["state"] == ACTIVE and p.get_state()["state"] == ACTIVE
        assert len(created) == 1 and p._session is created[0]
        s = created[0]
        assert s.prefix.startswith("fake-2") and s.output_dir == tmp and s.index == 1
        assert s.start_calls == [p.drops.summary()], "the drops snapshot the session's delta is measured from"
        assert "appsrc name=recsrc" in s.description and p._raw_caps in s.description
        assert f"location={tmp}/{s.prefix}" in s.description and s.encoded is False
        assert s.on_error == p._on_session_error


def test_activate_is_refused_when_already_recording_disabled_or_stopping():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        assert p.activate()["ok"]
        r = p.activate()
        assert not r["ok"] and r["error"] == "already recording" and len(created) == 1
        p, created, events = _pipe(tmp, enabled=False)
        r = p.activate()
        assert not r["ok"] and r["error"] == "recording disabled by config" and created == []
        p, created, events = _pipe(tmp)
        p._stopping = True
        assert not p.activate()["ok"] and created == []


def test_activate_start_failure_is_a_refusal_and_leaves_inactive():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        orig = p._session_factory

        def failing(*a, **k):
            s = orig(*a, **k)
            s.fail_start = True
            return s

        p._session_factory = failing
        r = p.activate()
        assert not r["ok"] and "no encoder" in r["error"]
        assert p._session is None and p.get_state()["state"] == INACTIVE


def test_deactivate_unpublishes_the_session_before_closing_it():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.activate()
        s = created[0]
        r = p.deactivate()
        assert r["ok"] and r["state"] == INACTIVE and p._session is None
        assert s.session_at_begin is None, "the feeders must stop seeing the session BEFORE its EOS"
        assert s.begin_calls == 1 and s.finish_calls[0][0] == SESSION_DRAIN_S
        assert p.get_state()["last_result"] is r
        r = p.deactivate()
        assert not r["ok"] and r["error"] == "not recording"


def test_two_sessions_get_distinct_prefixes():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.activate()
        open(os.path.join(tmp, created[0].prefix + ".csv"), "w").close()   # what the real session leaves
        p.deactivate()
        p.activate()
        assert created[0].prefix != created[1].prefix and created[1].index == 2


def test_raw_feed_goes_to_the_session_tiled_and_is_accounted():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p._on_frame(_stamp(1, 1_000), b"a" * 64)          # inactive: consumers only
        assert p.drops.frames == 1 and p.appsrc.pushed == [("buf", b"a" * 64, 0, 1)]
        p._tiler = lambda b: b[::-1]
        p.activate()
        p._on_frame(_stamp(2, 1_000 + INTERVAL), b"ab" * 32)
        s = created[0]
        assert s.pushes == [(b"ba" * 32, INTERVAL, 2, None)], "tiled bytes to the recorder, same PTS"
        assert p.appsrc.pushed[-1] == ("buf", b"ab" * 32, INTERVAL, 2), "the mosaic to the consumer tee"
        assert p.drops.frames == 2 and p.drops.enqueue_failures == 0


def test_a_dropped_recording_push_counts_a_skipped_one_does_not():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.activate()
        s = created[0]
        s.result = PushResult.DROPPED
        p._on_frame(_stamp(1, 1_000), b"a" * 64)
        assert p.drops.enqueue_failures == 1
        s.result = PushResult.SKIPPED
        p._on_frame(_stamp(2, 1_000 + INTERVAL), b"a" * 64)
        assert p.drops.enqueue_failures == 1 and p.drops.frames == 2


def test_stream_copy_decode_branch_never_feeds_or_accounts():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp, stream_copy=True)
        p.activate()
        p._on_frame(_stamp(1, 1_000), b"a" * 64)
        assert created[0].pushes == [] and p.drops.frames == 0 and p._base_ts is None
        assert p.appsrc.pushed == [("buf", b"a" * 64, 0, 1)], "consumers still get pixels"


def test_encoded_branch_owns_the_timeline_even_while_inactive():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp, stream_copy=True)
        p._on_encoded(_stamp(1, 1_000), b"j1", "image/jpeg")
        assert p._base_ts == 1_000 and p._last_pts == 0 and p.drops.frames == 1
        assert p._on_frame(_stamp(1, 1_000), b"a" * 64) is None
        assert p.appsrc.pushed[-1][2] == 0, "the decode branch reads the base the encoded branch set"
        p.activate()
        s = created[0]
        p._on_encoded(_stamp(2, 1_000 + INTERVAL), b"j2", "image/jpeg")
        assert s.pushes == [(b"j2", INTERVAL, 2, "image/jpeg")]
        s.result = PushResult.DROPPED
        p._on_encoded(_stamp(3, 1_000 + 2 * INTERVAL), b"j3", "image/jpeg")
        assert p.drops.enqueue_failures == 1 and p.drops.frames == 3


def test_forced_reencode_ignores_the_encoded_branch():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)          # _stream_copy False: _on_frame owns the timeline
        p._on_encoded(_stamp(1, 1_000), b"j1", "image/jpeg")
        assert p._base_ts is None and p.drops.frames == 0


def test_session_error_ends_the_session_not_the_process():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        ended = []
        p.on_session_ended = ended.append
        p.activate()
        s = created[0]
        s.error = "disk full"
        p._on_session_error(s)
        assert p._session is None and p.get_state()["state"] == INACTIVE
        assert s.finish_calls[0][0] == 0.0, "an errored pipeline may never EOS: don't wait for it"
        assert p._fatal is False and ended[0]["error"] == "disk full"
        p._on_session_error(s)                    # stale: already closed
        assert s.begin_calls == 1


def test_progress_fires_on_fragments_and_ticks_only_for_the_open_session():
    # The lifecycle republishes on progress; the pipeline decides WHEN: a file boundary in the open
    # session, and the periodic tick while one is open. A stale session's boundary (it already
    # closed) and a tick with nothing open must fire nothing -- and the tick then lets its source go.
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        hits = []
        p.on_session_progress = lambda: hits.append("p")
        assert p._progress_tick() is False and hits == []          # nothing open: no fire, source released
        p.activate()
        s = created[-1]
        assert s.on_fragment == p._on_session_fragment              # the session reports boundaries to the pipeline
        assert p._progress_timer is not None
        p._on_session_fragment(s)
        assert hits == ["p"]
        assert p._progress_tick() is True and hits == ["p", "p"]   # keeps ticking while open
        p.deactivate()
        assert p._progress_timer is None                            # removed on deactivate
        p._on_session_fragment(s)                                   # stale: already closed
        assert p._progress_tick() is False
        assert hits == ["p", "p"]


def test_session_error_is_fatal_only_when_nothing_could_reactivate():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.session_error_fatal = True
        p.activate()
        created[0].error = "disk full"
        p._on_session_error(created[0])
        assert p._fatal is True and p.had_error


def test_request_stop_finalizes_the_session_first_then_the_main_pipeline():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.activate()
        del events[:]
        p.request_stop()
        assert events == ["begin:1", "source-stop", "eos:camsrc", "finish:1"], \
            "recorder EOS releases blocked pushes before joining the source, then main EOS and drain"
        assert p._session is None and p._stopping and p.get_state()["state"] == INACTIVE
        assert created[0].finish_calls[0][0] == SESSION_DRAIN_S
        assert p.get_state()["last_result"]["ok"]


def test_shutdown_closes_a_session_the_error_path_left_open():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.pipeline = _MainPipeline(events)
        p.activate()
        del events[:]
        p.shutdown()                    # the main-bus ERROR path: loop quit without request_stop
        assert events[:4] == ["begin:1", "source-stop", "finish:1", "main:null"]
        assert "source-close" in events and p._session is None


def test_run_starts_the_boot_session_before_capture():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.pipeline = _MainPipeline(events)

        def on_playing():
            events.append("hook")
            assert p.activate()["ok"]
            GLib.idle_add(lambda: (p.loop.quit(), False)[1])
            return True

        p.run(on_playing=on_playing)
        assert events.index("main:playing") < events.index("hook") < events.index("source-start")
        assert created[0].start_calls, "the session is open before the first frame can arrive"
        assert "source-close" in events and p._session is None, "shutdown finalized it"


def test_run_aborts_when_the_boot_hook_fails():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.pipeline = _MainPipeline(events)
        p.run(on_playing=lambda: False)
        assert p.had_error and "source-start" not in events and "source-close" in events


def test_session_drain_fits_inside_the_core_stop_budget():
    # A cross-file invariant: the worst stop -- the larger of the force-quit timer and the session close,
    # then the health thread, the main pipeline, the reconnect join and the device release -- has to fit
    # inside the supervisor's CORE_STOP_GRACE_S, or kill() lands before the camera is released.
    import inspect
    from cam_driver.health import HealthMonitor
    from cam_driver.pipeline import _PIPELINE_NULL_S, _STUCK_SOURCE_S, STOP_BUDGET_S
    from cam_driver.session import SESSION_BEGIN_CLOSE_S, SESSION_CLOSE_S
    from supervisor import CORE_STOP_GRACE_S
    after = (inspect.signature(HealthMonitor.stop).parameters["timeout_s"].default
             + _PIPELINE_NULL_S + _RECONNECT_JOIN_S)
    hung_disk = max(5.0, SESSION_CLOSE_S) + after
    hung_feeder = max(5.0, SESSION_BEGIN_CLOSE_S + _STUCK_SOURCE_S) + after + _STUCK_SOURCE_S
    assert max(hung_disk, hung_feeder) <= STOP_BUDGET_S <= CORE_STOP_GRACE_S - 2, (hung_disk, hung_feeder)
    assert SESSION_CLOSE_S > SESSION_DRAIN_S, "a slow drain still leaves time to write the sidecar"
    assert SESSION_DRAIN_S <= 5.0, "keep the session drain inside the process-level 5 s convention"



def test_a_finished_playback_holds_when_told_finalizing_the_session_once():
    # docs/PLAYBACK.md `finished`: under an orchestrator the process stays up (keys served, restart
    # accepted) -- the open session is finalized exactly once and the lifecycle hears about it; a
    # restart from the end arms the next finish again. Without hold, or on an error, it stops.
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.source.finite = True
        p.hold_on_finish = True
        ended = []
        p.on_playback_finished = ended.append
        p.activate()
        p.source.finished = True
        assert p._watchdog() is True and p._held is True             # keeps watching
        assert p._session is None and p.get_state()["state"] == INACTIVE
        assert ended and ended[0]["ok"] and "source-stop" not in events   # the source is NOT stopped
        assert p._watchdog() is True and len(ended) == 1              # once, not per tick
        p.source.finished = False                                     # a restart from the end
        assert p._watchdog() is True and p._held is False
        p.source.finished = True
        assert p._watchdog() is True and len(ended) == 1              # nothing open this time: no hook
        assert not p._stopping

        p.source.finished_error = True                                # an error still ends the process
        assert p._watchdog() is False and p._stopping and p._fatal

    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.source.finite = True
        p.source.finished = True
        assert p._watchdog() is False and p._stopping and not p._fatal   # the bare tool: exit 0


def test_a_held_playback_republishes_its_last_frame_to_the_transport_only():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.transport_src = _Appsrc(events, "transport_src")
        p._width, p._height, p._gst_format = 8, 8, "GRAY8"
        p.source.playback = SimpleNamespace(state="playing")
        p._on_frame(_stamp(0, 10 ** 9), bytes(64))
        assert len(p.transport_src.pushed) == 1
        assert p._still_tick() is True and len(p.transport_src.pushed) == 1      # just published: idle
        p._still_pushed_mono = 0.0                                               # playing through SILENCE
        assert p._still_tick() is True and len(p.transport_src.pushed) == 2      # the frame again
        p.source.playback = SimpleNamespace(state="paused")
        p._still_pushed_mono = 0.0
        assert p._still_tick() is True and len(p.transport_src.pushed) == 3      # held: the frame again
        pushed = p.transport_src.pushed                                          # ("buf", payload, pts, fid)
        assert pushed[2][1] == pushed[0][1] and pushed[2][3] == pushed[0][3]      # the SAME frame ...
        assert pushed[0][2] < pushed[1][2] < pushed[2][2]                        # ... never the same timestamp
        assert p._still_tick() is True and len(p.transport_src.pushed) == 3      # rate-limited
        assert p.appsrc.pushed and len(p.appsrc.pushed) == 1                     # never the main/record feed
        p._stopping = True
        assert p._still_tick() is False


def test_coordinated_playback_never_injects_held_preview_frames_into_ros_transport():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.transport_src = _Appsrc(events, "transport_src")
        p._width, p._height, p._gst_format = 8, 8, "GRAY8"
        p.source.playback = SimpleNamespace(state="playing", coordinated=True)
        p._on_frame(_stamp(0, 10 ** 9), bytes(64))
        for state in ("playing", "paused", "finished"):
            p.source.playback.state = state
            p._still_pushed_mono = 0.0
            assert p._still_tick() is True
            assert len(p.transport_src.pushed) == 1
        p._on_frame(_stamp(1, 2 * 10 ** 9), bytes(64))
        assert len(p.transport_src.pushed) == 2


def test_a_held_frame_advances_the_transport_pts_and_the_resume_lands_after_it():
    # The reconnect loop a paused/finished `rig replay` showed on unixfd: the held frame went out
    # with its ORIGINAL PTS -- a repeated RTP timestamp the browser drops, so the dashboard's
    # stall watchdog cycled the session every ~20 s. The transport timeline must keep moving
    # through a hold, by the wall time held, and the first real frame after it must land after
    # the last held one -- not a hold's worth behind it. The main/record feed keeps the source PTS.
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.transport_src = _Appsrc(events, "transport_src")
        p._width, p._height, p._gst_format = 8, 8, "GRAY8"
        p.source.playback = SimpleNamespace(state="paused")
        p._on_frame(_stamp(0, 10 ** 9), bytes(64))
        wire = p.transport_src.pushed                            # ("buf", payload, pts, fid) tuples
        first = wire[0][2]
        for i in range(1, 4):                                    # three ticks of the hold
            p._still_pushed_mono = 0.0
            p._tpts_last_mono -= 1.0                             # a second of wall time passed
            assert p._still_tick() is True and len(wire) == i + 1
        pts = [b[2] for b in wire]
        assert all(b > a for a, b in zip(pts, pts[1:])), pts     # strictly advancing on the wire
        assert pts[-1] - first >= int(2.9e9)                     # by the time held (~1 s per tick)
        assert [b[3] for b in wire] == [0] * 4                   # still frame 0
        assert len(p.appsrc.pushed) == 1                         # the hold never fed camsrc/record

        p.source.playback = SimpleNamespace(state="playing")     # resume: the SOURCE timeline
        p._on_frame(_stamp(1, 10 ** 9 + INTERVAL), bytes(64))    # continues where it left off ...
        assert p.appsrc.pushed[1][2] == p.appsrc.pushed[0][2] + INTERVAL   # (source PTS, as before)
        assert wire[4][2] == pts[-1] + INTERVAL                  # ... the wire: after the last held
        p._on_frame(_stamp(2, 10 ** 9 + 2 * INTERVAL), bytes(64))
        assert wire[5][2] == pts[-1] + 2 * INTERVAL              # and the shift stays put


def test_a_known_discontinuity_counts_no_lost_frames():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p._on_frame(_stamp(0, 10 ** 9), bytes(64))
        p._on_frame(_stamp(1, 10 ** 9 + INTERVAL), bytes(64))
        p.source.discontinuity = True                     # a replay's next session starts at fid 40
        p._on_frame(_stamp(40, 10 ** 9 + 2 * INTERVAL), bytes(64))
        assert p.drops.frames_missing == 0 and p.drops.source_gaps == 0
        p._on_frame(_stamp(43, 10 ** 9 + 3 * INTERVAL), bytes(64))   # a REAL gap still counts
        assert p.drops.frames_missing == 2 and p.drops.source_gaps == 1


def test_health_treats_a_paused_or_finished_playback_as_idle_not_stalled():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp)
        p.source.playback = SimpleNamespace(state="paused")
        p._last_health_frames = p._n_pushed
        assert p._log_health() is True and p._stalled is False
        p.source.playback = SimpleNamespace(state="playing")
        assert p._log_health() is True and p._stalled is True         # no frames while playing IS a stall


def test_a_camera_with_new_parameter_sets_continues_in_a_new_session():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp, stream_copy=True)
        progress, ended = [], []
        p.on_session_progress, p.on_session_ended = lambda: progress.append(1), ended.append
        assert p.activate(run_id="run7")["ok"]
        old = created[0]
        old.on_format_change(old)
        assert len(created) == 2 and p._session is created[1] and p.get_state()["state"] == ACTIVE
        assert old.finish_calls and "run7" in created[1].prefix and created[1].prefix != old.prefix
        assert progress and not ended, "to the lifecycle this is a new file, not the end of the recording"
        old.on_format_change(old)
        assert len(created) == 2, "a late report from a closed session is ignored"


def test_a_new_session_that_cannot_open_is_reported_as_the_end_of_the_recording():
    with tempfile.TemporaryDirectory() as tmp:
        p, created, events = _pipe(tmp, stream_copy=True)
        ended = []
        p.on_session_ended = ended.append
        assert p.activate()["ok"]

        def refuse(*_a, **_k):
            raise RuntimeError("disk full")
        p._session_factory, p.session_error_fatal = refuse, True
        created[0].on_format_change(created[0])
        assert p.get_state()["state"] == INACTIVE and "disk full" in ended[0]["error"]
        assert p.had_error, "no control plane to start it again: exit, like any other recorder failure"


def _main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        setup_function()
        try:
            t()
        finally:
            teardown_function()
        print(f"  ok  {t.__name__}")
    print(f"{len(tests)} passed")


if __name__ == "__main__":
    _main()
