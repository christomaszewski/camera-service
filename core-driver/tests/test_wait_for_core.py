"""The ROS bridges' start script waits for a core that serves its socket (plugins/ros*-bridge/wait_for_core.py).

Pure Python, no GStreamer. Linux only: the check rests on how its kernel answers."""
import importlib.util
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

import pytest

PLUGINS = Path(__file__).resolve().parents[2] / "plugins"
SCRIPT = PLUGINS / "ros2-bridge" / "wait_for_core.py"
pytestmark = [pytest.mark.skipif(not SCRIPT.exists(), reason="core-driver/ on its own"),
              pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux only")]


@pytest.fixture
def state():
    spec = importlib.util.spec_from_file_location("wait_for_core", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.state


def _dead(path):
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(str(path))


def _start(path, seconds, *command):
    return subprocess.Popen([sys.executable, str(SCRIPT), str(path), str(seconds), *command],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def test_both_ros_bridges_wait_the_same_way():
    assert SCRIPT.read_text() == (PLUGINS / "ros1-bridge" / "wait_for_core.py").read_text()


def test_a_dead_socket_is_not_a_core_and_a_live_one_never_notices(tmp_path, state):
    path = tmp_path / "frames"
    assert "No such file" in state(str(path))
    _dead(path)
    assert "refused" in state(str(path))
    path.unlink()
    with socket.socket(socket.AF_UNIX) as core:
        core.bind(str(path))
        core.listen()
        core.settimeout(0.3)
        assert state(str(path)) is None
        with pytest.raises(socket.timeout):     # a consumer that connects and leaves ends the shm transport
            core.accept()


def test_the_command_starts_once_the_core_serves(tmp_path):
    path = tmp_path / "frames"
    _dead(path)
    bridge = _start(path, 20, "echo", "bridge")
    time.sleep(0.7)
    assert bridge.poll() is None, "started on a dead socket"
    path.unlink()
    with socket.socket(socket.AF_UNIX) as core:
        core.bind(str(path))
        core.listen()
        out, err = bridge.communicate(timeout=5)
    assert (bridge.returncode, out, err) == (0, "bridge\n", "")


def test_the_command_starts_without_a_core_in_the_end(tmp_path):
    out, err = _start(tmp_path / "frames", 0.3, "sh", "-c", "echo bridge; exit 3").communicate(timeout=5)
    assert out == "bridge\n" and "is not served after 0.3 s (No such file or directory)" in err


@pytest.mark.parametrize("number", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_while_waiting_is_immediate(tmp_path, number):
    bridge = _start(tmp_path / "frames", 30, "echo", "bridge")
    time.sleep(0.5)
    bridge.send_signal(number)
    out, _err = bridge.communicate(timeout=2)
    assert bridge.returncode == 128 + number and out == ""


def test_the_command_gets_the_usual_sigpipe(tmp_path):
    # python ignores it, and would hand that on to everything ROS starts
    bridge = _start(tmp_path / "frames", 0, "sh", "-c", "kill -PIPE $$; echo survived")
    out, _err = bridge.communicate(timeout=5)
    assert bridge.returncode == -signal.SIGPIPE and out == ""
