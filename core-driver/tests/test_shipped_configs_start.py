"""Every shipped config gets as far as its source object in a process where nothing has initialised GStreamer.

A process of its own, because the other tests call Gst.init() on import, and the core does so late: caps parsed
before that are a segmentation fault, which `camera.type: shm` once had at every start.
"""
from pathlib import Path
import subprocess
import sys

CORE = Path(__file__).resolve().parents[1]
CHILD = """
import os, sys
from cam_driver.config import load_config
from cam_driver.sources import make_source
for path in sys.argv[1:]:
    cfg = load_config(path)
    child = os.fork()                       # each one starts from the state the core starts in
    if child == 0:
        try:
            make_source(cfg)
        except Exception as error:          # no camera, no recording to replay: a message, not a crash
            print(path, "raised", type(error).__name__, flush=True)
        os._exit(0)
    print(path, "status", os.waitpid(child, 0)[1], flush=True)
"""


def test_no_shipped_config_crashes_the_core_before_gstreamer_is_initialised():
    configs = sorted(str(p.relative_to(CORE)) for p in (CORE / "config").rglob("*.yaml"))
    done = subprocess.run([sys.executable, "-c", CHILD, *configs], cwd=CORE, capture_output=True, text=True, timeout=40)
    assert done.returncode == 0, done.stderr
    assert [line for line in done.stdout.splitlines() if " status " in line] == [f"{c} status 0" for c in configs]
