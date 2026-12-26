"""Tests for config parsing (pure dict -> AppConfig; no YAML/GStreamer needed).

Run: python3 core-driver/tests/test_config.py
"""
import logging
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from cam_driver.config import (hold_on_finish, lifecycle_state_file, parse_config,  # noqa: E402
                               resolve_input_path, resolve_recording_dir,
                               unique_run_prefix)
from cam_driver.sources import make_source  # noqa: E402


def test_transport_defaults():
    c = parse_config({})
    assert c.transport.plugin_endpoint.enabled is True
    assert c.transport.plugin_endpoint.socket_path == "/tmp/cam/frames"
    assert c.transport.plugin_endpoint.max_rate_hz == 0.0
    assert c.transport.raw_endpoint.enabled is False
    assert c.plugins == []


def test_partial_endpoint_overlay_keeps_defaults():
    # supplying only max_rate_hz must not clobber the default enabled/socket_path
    c = parse_config({"transport": {"plugin_endpoint": {"max_rate_hz": 10}}})
    assert c.transport.plugin_endpoint.max_rate_hz == 10
    assert c.transport.plugin_endpoint.enabled is True
    assert c.transport.plugin_endpoint.socket_path == "/tmp/cam/frames"


def test_raw_endpoint_enable():
    c = parse_config({"transport": {"raw_endpoint": {"enabled": True, "socket_path": "/tmp/x"}}})
    assert c.transport.raw_endpoint.enabled is True
    assert c.transport.raw_endpoint.socket_path == "/tmp/x"


def test_plugins_parsed_with_params():
    # the documented shape: plugin-specific keys nest under `params:` (what every sensor
    # config and tools/sensor_env.py use)
    c = parse_config({"plugins": [
        {"name": "ros2-bridge", "enabled": True,
         "params": {"topic": "/cam/image", "frame_id": "camera"}},
        {"name": "mqtt", "enabled": False},
        {"no_name": "skipped"},
    ]})
    assert [p.name for p in c.plugins] == ["ros2-bridge", "mqtt"]   # nameless entry dropped
    assert c.plugins[0].enabled is True
    assert c.plugins[0].params == {"topic": "/cam/image", "frame_id": "camera"}
    assert c.plugins[1].enabled is False


def test_plugin_flat_extras_still_collected():
    # bare top-level extras remain a fallback; an explicit `params:` map wins on collision
    c = parse_config({"plugins": [
        {"name": "ros2-bridge", "topic": "/flat", "extra": 1,
         "params": {"topic": "/nested", "frame_id": "camera"}},
    ]})
    assert c.plugins[0].params == {"topic": "/nested", "frame_id": "camera", "extra": 1}


def test_plugin_command_and_restart():
    c = parse_config({"plugins": [
        {"name": "probe", "command": ["python3", "x.py"], "restart": False, "extra": 1},
    ]})
    p = c.plugins[0]
    assert p.command == ["python3", "x.py"]
    assert p.restart is False
    assert p.params == {"extra": 1}   # command/restart are not left in params


# ---- camera (general block) + source `type` ----------------------------------
def test_camera_defaults_to_gige():
    c = parse_config({})
    assert c.camera.type == "gige"
    assert c.camera.frame_rate is None
    assert c.camera.reconnect is True and c.camera.reconnect_timeout_s == 5.0
    assert (c.camera.reconnect_backoff_s, c.camera.reconnect_backoff_max_s) == (1.0, 30.0)


def test_camera_type_parsed():
    assert parse_config({"camera": {"type": "usb"}}).camera.type == "usb"
    assert parse_config({"camera": {"type": "rtsp"}}).camera.type == "rtsp"


def test_make_source_unknown_raises():
    # factory dispatch is testable without a source's native deps (impls import lazily)
    try:
        make_source(parse_config({"camera": {"type": "nope"}}))
        assert False, "expected ValueError"
    except ValueError:
        pass


# ---- gige block --------------------------------------------------------------
def test_gige_defaults():
    g = parse_config({}).gige
    assert g.pixel_format == "Mono8" and g.camera_id is None
    assert g.timestamp_source == "ptp_chunk" and g.ptp_enable is True


def test_gige_block_parsed_with_roi():
    c = parse_config({"camera": {"type": "gige"},
                      "gige": {"camera_id": "Lucid-1", "pixel_format": "Mono16", "ptp_enable": False,
                               "roi": {"x": 4, "y": 8, "width": 64, "height": 32}}})
    assert c.gige.camera_id == "Lucid-1" and c.gige.pixel_format == "Mono16"
    assert c.gige.ptp_enable is False
    assert (c.gige.roi.x, c.gige.roi.width, c.gige.roi.height) == (4, 64, 32)


def _parse_logged(raw):
    """(config, what the parser logged). Not caplog: this file also runs without pytest."""
    said, handler = [], logging.Handler()
    handler.emit = lambda record: said.append(record.getMessage())
    logger = logging.getLogger("cam_driver.config")
    logger.addHandler(handler)
    try:
        return parse_config(raw), "\n".join(said)
    finally:
        logger.removeHandler(handler)


def test_unknown_keys_ignored():
    c, said = _parse_logged({"name": "cam_a", "service": "camera-service", "newer_section": {"a": 1},
                             "gige": {"pixel_format": "Mono12", "totally_unknown": 5}})
    assert c.gige.pixel_format == "Mono12"
    assert "gige.totally_unknown" in said and "newer_section" in said      # ... but not silently
    assert "config: name " not in said and "config: service " not in said


def _refused(raw):
    try:
        parse_config(raw)
    except ValueError as e:
        return str(e)
    raise AssertionError(f"accepted: {raw}")


def test_a_misspelled_setting_is_an_error_that_names_the_right_one():
    # Ignored, each of these left the setting at its default: recording on, booting active, ...
    for raw, wrong, right in (
            ({"recordng": {"enabled": False}}, "recordng", "recording"),
            ({"control": {"intial_state": "inactive"}}, "control.intial_state", "initial_state"),
            ({"recording": {"enabeld": False}}, "recording.enabeld", "enabled"),
            ({"recording": {"segment-second": 5}}, "recording.segment-second", "segment_seconds"),
            ({"camera": {"reconnect_timeout": 9}}, "camera.reconnect_timeout", "reconnect_timeout_s"),
            ({"gige": {"roi": {"widht": 64}}}, "gige.roi.widht", "width"),
            ({"transport": {"plugin_endpiont": {}}}, "transport.plugin_endpiont", "plugin_endpoint"),
            ({"transport": {"plugin_endpoint": {"max_rate_hzz": 5}}}, "plugin_endpoint.max_rate_hzz", "max_rate_hz"),
            ({"health": {"interval": 5}}, "health.interval", "interval_s"),
            ({"plugins": [{"name": "ros2-bridge", "isolaton": "container"}]}, "ros2-bridge.isolaton", "isolation")):
        message = _refused(raw)
        assert wrong in message and repr(right) in message, message
    # A knob of a newer version that only resembles one of ours is not a typo.
    parse_config({"recording": {"x264_crf_max": 30, "bitrate": 5}, "transport": {"max_clients": 3}})


def test_booleans_are_booleans():
    for word, want in (("false", False), ("No", False), ("off", False), (0, False), ("true", True), ("on", True), (1, True)):
        c = parse_config({"recording": {"enabled": word}, "camera": {"reconnect": word}, "gige": {"fake": word},
                          "transport": {"raw_endpoint": {"enabled": word}},
                          "plugins": [{"name": "p", "enabled": word, "restart": word}]})
        got = (c.recording.enabled, c.camera.reconnect, c.usb.reconnect, c.gige.fake,
               c.transport.raw_endpoint.enabled, c.plugins[0].enabled, c.plugins[0].restart)
        assert all(value is want for value in got), (word, got)
    assert "recording.enabled" in _refused({"recording": {"enabled": "maybe"}})
    assert "plugins.p.enabled" in _refused({"plugins": [{"name": "p", "enabled": 2}]})


def test_null_means_not_set():
    # rig deletes a key that is null; run without it, the same file must mean the same thing.
    c = parse_config({"recording": {"enabled": None, "segment_seconds": None, "name_prefix": None}, "control": None,
                      "camera": {"reconnect": None}, "health": {"interval_s": None}, "replay": {"speed": None},
                      "transport": {"plugin_endpoint": {"enabled": None, "socket_path": None}},
                      "plugins": [{"name": "p", "enabled": None, "isolation": None}]})
    d = parse_config({"plugins": [{"name": "p"}]})
    assert c == d
    assert parse_config({"camera": {"frame_rate": None}, "gige": {"pixel_format": None}}).gige.pixel_format is None


def test_a_section_that_is_not_a_map_is_named():
    assert "recording" in _refused({"recording": True})
    assert "transport.raw_endpoint" in _refused({"transport": {"raw_endpoint": "on"}})
    assert "secret" not in _refused({"rtsp": "rtsp://user:secret@10.0.0.1/main"})


def test_every_shipped_config_loads_without_a_complaint():
    import glob
    import yaml
    files = glob.glob(os.path.join(os.path.dirname(__file__), "..", "config", "**", "*.yaml"), recursive=True)
    assert len(files) > 5
    for path in files:
        with open(path) as f:
            _config, said = _parse_logged(yaml.safe_load(f))
        assert not said, f"{path}: {said}"


# ---- usb block ---------------------------------------------------------------
def test_usb_config_defaults():
    u = parse_config({}).usb
    assert (u.device, u.fake, u.pixel_format) == ("/dev/video0", False, "GRAY8")
    assert u.sof_timestamps is False        # SOF (v4l2 driver ts) is opt-in; default = arrival


def test_usb_block_parsed():
    c = parse_config({"camera": {"type": "usb"},
                      "usb": {"fake": True, "width": 640, "height": 480, "device": "/dev/video2",
                              "sof_timestamps": True}})
    assert c.camera.type == "usb"
    assert c.usb.fake is True and (c.usb.width, c.usb.height) == (640, 480)
    assert c.usb.device == "/dev/video2" and c.usb.sof_timestamps is True


# ---- rtsp block --------------------------------------------------------------
def test_rtsp_config_defaults():
    r = parse_config({}).rtsp
    assert (r.codec, r.latency_ms) == ("h264", 200) and r.url.startswith("rtsp://")
    assert r.probe is True        # self-configure from the live stream by default
    assert r.decoder == "auto"    # HW when present unless explicitly forced to software


def test_rtsp_block_parsed():
    c = parse_config({"camera": {"type": "rtsp"},
                      "rtsp": {"url": "rtsp://x/y", "codec": "mjpeg", "probe": False, "protocols": "tcp",
                               "decoder": "software"}})
    assert c.camera.type == "rtsp"
    assert (c.rtsp.url, c.rtsp.codec, c.rtsp.protocols) == ("rtsp://x/y", "mjpeg", "tcp")
    assert c.rtsp.probe is False
    assert c.rtsp.decoder == "software"


# ---- general -> source overlay (the symmetric schema's key behaviour) --------
def test_frame_rate_overlay():
    # camera.frame_rate (general) overlays every source's effective config...
    c = parse_config({"camera": {"frame_rate": 20.0}})
    assert c.gige.frame_rate == 20.0 and c.usb.frame_rate == 20.0 and c.rtsp.frame_rate == 20.0
    # ...and when unset, each source keeps its own sensible default.
    d = parse_config({})
    assert d.gige.frame_rate is None and d.usb.frame_rate == 30.0 and d.rtsp.frame_rate == 30.0


def test_reconnect_overlay():
    # reconnect is GENERAL -> set once under camera:, overlaid onto the active source's config.
    c = parse_config({"camera": {"type": "usb", "reconnect": False, "reconnect_timeout_s": 7.0}})
    assert c.usb.reconnect is False and c.usb.reconnect_timeout_s == 7.0
    assert c.gige.reconnect is False and c.rtsp.reconnect is False   # overlaid onto all source blocks
    # default: on, 5s, on every source.
    d = parse_config({})
    assert d.gige.reconnect is True and d.gige.reconnect_timeout_s == 5.0
    assert d.usb.reconnect is True and d.rtsp.reconnect_timeout_s == 5.0


# ---- numeric coercion + legible errors (a YAML typo must fail fast, naming the field) -------
def test_numeric_fields_coerced_from_strings():
    # quoted / env-sourced numerics coerce to the annotated type
    c = parse_config({"camera": {"type": "usb"}, "usb": {"width": "1920", "height": "1080"}})
    assert (c.usb.width, c.usb.height) == (1920, 1080)
    assert isinstance(c.usb.width, int) and isinstance(c.usb.height, int)
    f = parse_config({"camera": {"frame_rate": "24"}})          # Optional[float] coerces too
    assert f.usb.frame_rate == 24.0 and isinstance(f.usb.frame_rate, float)


def test_numeric_typo_raises_named_error():
    # the real-world bug: `height: 1080p` -> a clear, field-named error, not a cryptic int() crash
    try:
        parse_config({"camera": {"type": "usb"}, "usb": {"width": 1920, "height": "1080p"}})
        assert False, "expected ValueError"
    except ValueError as e:
        assert "UsbConfig.height" in str(e) and "1080p" in str(e)


def test_numeric_field_rejects_bool():
    # bool subclasses int; int(True)==1 would pass silently -> reject it explicitly, named
    try:
        parse_config({"usb": {"width": True}})
        assert False, "expected ValueError"
    except ValueError as e:
        assert "UsbConfig.width" in str(e)


def test_optional_numeric_none_stays_none():
    # Optional[float] with no value stays None (gige's default), never coerced to 0.0
    assert parse_config({"camera": {"type": "gige"}}).gige.frame_rate is None


def test_transport_endpoint_numeric_coerced():
    # coercion also covers the merged transport endpoints, not just _build dataclasses
    c = parse_config({"transport": {"plugin_endpoint": {"max_rate_hz": "10"}}})
    assert c.transport.plugin_endpoint.max_rate_hz == 10.0
    assert c.transport.plugin_endpoint.enabled is True   # merge still preserves the default


def test_resolve_recording_dir():
    # Semantics by SHAPE (no magic values): "" = managed default, relative = subdir under the
    # managed recordings root (replacing <instance>), absolute = verbatim pin.
    R = resolve_recording_dir
    assert R("", "", "") == "/data/recordings"                     # bare run -> dev-bind default
    assert R("", "/data", "cam_usb") == "/data/recordings/cam_usb"  # rig: root off RDD + per-sensor
    assert R("", "/mnt/store/", "cam_a") == "/mnt/store/recordings/cam_a"  # any RDD; trailing / trimmed
    assert R("", "", "cam_b") == "/data/recordings/cam_b"          # cam-up standalone: instance, no RDD
    assert R("", "/data", "") == "/data/recordings"                # RDD, no instance -> rooted, not namespaced
    assert R("/mnt/custom/rec", "/data", "cam_usb") == "/mnt/custom/rec"   # absolute pin -> untouched
    # the pre-v1.6 sentinel is just another absolute pin now (warned about, but honored verbatim)
    assert R("/data/recordings", "/mnt/store", "cam_a") == "/data/recordings"


def test_resolve_recording_dir_relative():
    R = resolve_recording_dir
    # a relative path REPLACES the <instance> segment under the managed recordings root
    assert R("thermal-bay-2", "/data", "cam_a") == "/data/recordings/thermal-bay-2"
    assert R("bay2/thermal", "/data", "cam_a") == "/data/recordings/bay2/thermal"  # nesting ok
    assert R("thermal", "", "cam_a") == "/data/recordings/thermal"  # standalone: same rule, dev root
    assert R(".", "/data", "cam_a") == "/data/recordings"          # '.' = the recordings root itself
    # an escaping relative path is refused -> the default layout (never outside the root)
    assert R("../elsewhere", "/data", "cam_a") == "/data/recordings/cam_a"
    assert R("a/../../..", "/data", "") == "/data/recordings"


def test_resolve_recording_dir_run_registry():
    # rig's run registry (ROADMAP 3c): the data root carries runs/<id>/ + a RELATIVE `current`
    # symlink marking the open run. Recordings must land INSIDE the open run, pinned at resolve
    # time -- and an untrustworthy registry must degrade to the flat layout, never to a path
    # outside the root (in-container that can be an unmounted path = recordings lost with the
    # container's writable layer).
    import tempfile
    R = resolve_recording_dir
    with tempfile.TemporaryDirectory() as d:
        run_id = "20260819T120000Z_test"
        os.makedirs(os.path.join(d, "runs", run_id))
        os.symlink(os.path.join("runs", run_id), os.path.join(d, "current"))
        run = os.path.realpath(os.path.join(d, "runs", run_id))
        assert R("", d, "cam_a") == f"{run}/recordings/cam_a"                  # open run -> inside it
        assert R("", d, "") == f"{run}/recordings"                             # instance still optional
        assert R("front", d, "cam_a") == f"{run}/recordings/front"             # relative subdir: inside the run too
        assert R("/mnt/custom/rec", d, "cam_a") == "/mnt/custom/rec"           # absolute pin still wins
    with tempfile.TemporaryDirectory() as d:
        assert R("", d, "cam_a") == f"{d}/recordings/cam_a"                    # no registry -> flat
    with tempfile.TemporaryDirectory() as d:
        os.symlink(os.path.join("runs", "gone"), os.path.join(d, "current"))   # dangling link -> flat
        assert R("", d, "cam_a") == f"{d}/recordings/cam_a"
    with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as outside:
        os.symlink(outside, os.path.join(d, "current"))                        # escapes the root -> flat
        assert R("", d, "cam_a") == f"{d}/recordings/cam_a"


def test_unique_run_prefix():
    # a restart must yield a fresh prefix (same-second restarts get a .N suffix, not a collision)
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        p1 = unique_run_prefix(d, "cam", _now=1700000000)
        assert p1 == "cam-20231114-221320"                        # UTC stamp, deterministic for _now
        open(os.path.join(d, f"{p1}-00000.mkv"), "w").close()     # simulate that run's outputs
        open(os.path.join(d, f"{p1}.csv"), "w").close()
        p2 = unique_run_prefix(d, "cam", _now=1700000000)         # crash loop inside the same second
        assert p2 == f"{p1}.2"
        open(os.path.join(d, f"{p2}.csv"), "w").close()
        assert unique_run_prefix(d, "cam", _now=1700000000) == f"{p1}.3"
        # a different second never collides with the old run
        assert unique_run_prefix(d, "cam", _now=1700000001) == "cam-20231114-221321"
    # output dir not created yet -> nothing to collide with
    assert unique_run_prefix("/nonexistent-dir-for-test", "cam", _now=1700000000) == "cam-20231114-221320"


# ---- playback blocks (replay / pcap) -----------------------------------------
def test_replay_block_defaults_and_parse():
    r = parse_config({}).replay
    assert (r.path, r.run, r.speed, r.loop, r.retime, r.decoder) == ("", "", 1.0, False, "original", "auto")
    c = parse_config({"camera": {"type": "replay"},
                      "replay": {"path": "/data/runs/x", "speed": 0, "loop": True, "retime": "wall"}})
    assert c.camera.type == "replay"
    assert (c.replay.path, c.replay.speed, c.replay.loop, c.replay.retime) == ("/data/runs/x", 0.0, True, "wall")


def test_pcap_block_defaults_and_parse():
    p = parse_config({}).pcap
    assert (p.pixel_format, p.width, p.height) == ("GRAY16_LE", 640, 512)
    assert p.bus is None and p.device is None and p.endpoint is None
    c = parse_config({"camera": {"type": "pcap"},
                      "pcap": {"path": "/input/cam.pcapng", "pixel_format": "MJPEG",
                               "width": 1280, "height": "720", "device": 5}})
    assert (c.pcap.width, c.pcap.height, c.pcap.device) == (1280, 720, 5)   # "720" coerced


def test_pcap_numeric_typo_is_legible():
    try:
        parse_config({"pcap": {"width": "640px"}})
        raise AssertionError("expected ValueError")
    except ValueError as e:
        assert "PcapConfig.width" in str(e)


def test_playback_speed_must_not_be_negative_but_zero_is_the_drain_mode():
    for block in ("replay", "pcap"):
        try:
            parse_config({block: {"speed": -1}})
            assert False, "expected ValueError"
        except ValueError as e:
            assert f"{block}.speed" in str(e)
    assert parse_config({"replay": {"speed": 0}}).replay.speed == 0     # as fast as the pipeline drains


def test_pcap_source_needs_a_path():
    # an empty path used to surface as FileNotFoundError('') deep in the parser; name the knob instead
    try:
        parse_config({"camera": {"type": "pcap"}})
        assert False, "expected ValueError"
    except ValueError as e:
        assert "pcap.path" in str(e)
    assert parse_config({"pcap": {}}).pcap.path == ""   # only required when the source IS pcap


def test_general_frame_rate_overlays_playback_blocks():
    c = parse_config({"camera": {"frame_rate": 42.0}})
    assert c.replay.frame_rate == 42.0 and c.pcap.frame_rate == 42.0
    # and stays None when unset (playback derives its own rate from the data)
    c2 = parse_config({})
    assert c2.replay.frame_rate is None and c2.pcap.frame_rate is None


def test_resolve_input_path_absolute_pins_verbatim():
    # An absolute pcap/replay path is the SAME path on the host and in the container (cam-up
    # self-maps the bind), so it must survive untouched -- whatever the input root says.
    assert resolve_input_path("/data/captures/t.pcapng", "/input") == "/data/captures/t.pcapng"
    assert resolve_input_path("/data/captures/t.pcapng", "") == "/data/captures/t.pcapng"


def test_resolve_input_path_relative_rides_the_input_mount():
    # A bare name is the portable shape: only the FOLDER is deployment-specific.
    assert resolve_input_path("thermal.pcapng", "/data/captures") == "/data/captures/thermal.pcapng"
    assert resolve_input_path("runs/a.pcapng", "/data/captures") == "/data/captures/runs/a.pcapng"
    # trailing slashes on the root must not double up
    assert resolve_input_path("t.pcapng", "/data/captures/") == "/data/captures/t.pcapng"


def test_resolve_input_path_defaults_to_the_documented_mount_point():
    # No CAM_INPUT_DIR (a bare `docker run`, or cam-up's dev default) -> /input, the mount point
    # README.md and config/pcap-thermal.yaml have documented by hand since playback landed.
    assert resolve_input_path("thermal.pcapng") == "/input/thermal.pcapng"
    assert resolve_input_path("thermal.pcapng", "  ") == "/input/thermal.pcapng"


def test_resolve_input_path_leaves_an_unset_path_alone():
    # "" must stay "" so parse_config's `pcap.path: required` error is what the user sees,
    # rather than a confusing "/input" that was never asked for.
    assert resolve_input_path("", "/input") == ""
    assert resolve_input_path("   ", "/input") == ""


def test_control_defaults_boot_active_and_remember():
    # Every existing config (no `control:` block) must behave exactly as before: record from frame one.
    c = parse_config({})
    assert c.control.initial_state == "active"
    assert c.control.resume_state is True
    assert c.control.state_file == ""


def test_control_initial_state_is_validated():
    assert parse_config({"control": {"initial_state": "inactive"}}).control.initial_state == "inactive"
    assert parse_config({"control": {"initial_state": " Active\n"}}).control.initial_state == "active"
    try:
        parse_config({"control": {"initial_state": "activ"}})
    except ValueError as e:
        assert "initial_state" in str(e) and "activ" in str(e)
    else:
        raise AssertionError("a typo'd initial_state must fail at parse time, not boot the wrong way")


def test_lifecycle_state_file_sits_next_to_the_transport_sockets():
    # The socket volume is external and per-sensor, so it outlives the container: the right place for
    # a state a crash restart should find.
    assert lifecycle_state_file(parse_config({})) == "/tmp/cam/lifecycle.state"
    c = parse_config({"transport": {"plugin_endpoint": {"socket_path": "/run/x/frames"}}})
    assert lifecycle_state_file(c) == "/run/x/lifecycle.state"
    c = parse_config({"control": {"state_file": "/var/lib/cam/state"}})
    assert lifecycle_state_file(c) == "/var/lib/cam/state"


def _main():
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print(f"  ok  {t.__name__}")
    print(f"{len(tests)} passed")



def test_playback_block_defaults_and_parse():
    c = parse_config({})
    assert c.playback.initial_state == "playing" and c.playback.on_finish == "auto"
    assert c.playback.start_at_unix_s is None and c.playback.epoch_unix_ns is None
    c = parse_config({"playback": {"initial_state": "Paused", "start_at_unix_s": "1757200000.5",
                                   "epoch_unix_ns": "1757199000000000000", "from_s": 2, "to_s": 30,
                                   "on_finish": "hold"}})
    assert c.playback.initial_state == "paused" and c.playback.start_at_unix_s == 1757200000.5
    assert c.playback.epoch_unix_ns == 1757199000000000000 and (c.playback.from_s, c.playback.to_s) == (2.0, 30.0)
    assert c.playback.on_finish == "hold"


def test_playback_block_is_validated():
    for bad, needle in (({"initial_state": "stopped"}, "initial_state"),
                        ({"on_finish": "loop"}, "on_finish"),
                        ({"from_s": -1}, "from_s"),
                        ({"from_s": 5, "to_s": 5}, "to_s")):
        try:
            parse_config({"playback": bad})
        except ValueError as e:
            assert needle in str(e)
        else:
            raise AssertionError(f"{bad} must be refused")


def test_hold_on_finish_follows_the_control_plane_unless_told():
    assert hold_on_finish(parse_config({})) is True                                   # control on by default
    assert hold_on_finish(parse_config({"control": {"enabled": False}})) is False     # nothing could restart it
    assert hold_on_finish(parse_config({"control": {"enabled": False}, "playback": {"on_finish": "hold"}})) is True
    assert hold_on_finish(parse_config({"playback": {"on_finish": "exit"}})) is False


# ---- shm input block --------------------------------------------------------------------
def test_shm_config_defaults_and_parse():
    c = parse_config({})
    assert (c.shm.socket_path, c.shm.framing, c.shm.pixel_format) == ("/tmp/cam/in", "raw", "RGB")
    assert (c.shm.width, c.shm.height, c.shm.frame_rate) == (640, 480, 10.0) and c.shm.reconnect is True
    c = parse_config({"camera": {"type": "shm", "frame_rate": 15, "reconnect": False},
                      "shm": {"socket_path": "/tmp/cam/preview", "framing": "Header", "pixel_format": "GRAY8",
                              "width": 1024, "height": 384}})
    assert c.camera.type == "shm" and c.shm.framing == "header" and c.shm.socket_path == "/tmp/cam/preview"
    assert (c.shm.pixel_format, c.shm.width, c.shm.height) == ("GRAY8", 1024, 384)
    assert c.shm.frame_rate == 15.0 and c.shm.reconnect is False      # the general camera: block overlays


def test_shm_config_is_validated():
    for bad, needle in (({"framing": "framed"}, "shm.framing"), ({"socket_path": ""}, "shm.socket_path")):
        try:
            parse_config({"camera": {"type": "shm"}, "shm": bad})
        except ValueError as e:
            assert needle in str(e)
        else:
            raise AssertionError(f"{bad} must be refused")


if __name__ == "__main__":
    _main()


def test_shm_framing_unixfd_is_accepted_and_normalized():
    c = parse_config({"camera": {"type": "shm"},
                      "shm": {"socket_path": "/tmp/cam/in", "framing": "UnixFD", "pixel_format": "BayerRG8",
                              "width": 320, "height": 240}})
    assert c.shm.framing == "unixfd"
    assert (c.shm.pixel_format, c.shm.width, c.shm.height) == ("BayerRG8", 320, 240)
