#!/usr/bin/env python3
"""wait_for_core.py <socket> <seconds> <command...>: run the command once the core serves the socket.

A socket FILE is not enough. One left by a core that was killed (power loss, OOM) stays in the volume and
refuses connections until the next core has opened its camera and bound it again.

It must not connect to find out: on the shm transport a consumer that connects and leaves at once is an
error that ends the core. Addressing the socket as the wrong TYPE asks without the core noticing. Linux looks
for whoever has it bound before it compares types: EPROTOTYPE = somebody has, ECONNREFUSED = a dead file.

After <seconds> the command runs all the same: the bridge then says what is wrong and exits, and the
container's restart policy starts over here.

THE SAME FILE in plugins/ros1-bridge and plugins/ros2-bridge (core-driver/tests/test_wait_for_core.py).
"""
import errno
import os
import signal
import socket
import sys
import time


def state(path):
    """None when a process has the socket bound, else why a consumer could not connect."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        error = s.connect_ex(path)
    return None if error == errno.EPROTOTYPE else os.strerror(error)


def main(path, seconds, *command):
    # bash would sit on a signal until its child is done; and as pid 1 nothing has a default action
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda number, _frame: sys.exit(128 + number))
    deadline = time.monotonic() + float(seconds)
    while (why := state(path)) is not None:
        if time.monotonic() >= deadline:
            print("%s is not served after %s s (%s); starting anyway" % (path, seconds, why), file=sys.stderr, flush=True)
            break
        time.sleep(0.2)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)      # python ignores it, and the command would inherit that
    os.execvp(command[0], command)


if __name__ == "__main__":
    main(*sys.argv[1:])
