"""Keeps one consumer that stopped reading from starving the others.

unixfdsink and shmsink send every frame to every consumer over a stream socket, and keep the frame
until that consumer has given it back. For a consumer that is connected but no longer reads (hung,
stopped, sitting in a debugger) that means:
  unixfdsink  keeps every frame published since, until the socket buffer is full (140-290 frames,
              over 1 GB at 5 MP), then blocks in send() holding the lock its state change needs:
              no consumer gets another frame and the pipeline cannot be stopped.
  shmsink     runs out of shared memory; no consumer gets another frame.
Neither element has a limit or a timeout for this, and unixfdsink has no way to drop a client.

The kernel does tell how much a peer has left unread, so the feeder asks before publishing. A consumer
that is too far behind holds back publishing for everyone, before the socket buffer can fill. One that
then still reads nothing is cut off by shutting its connection down: the sink drops the client and its
frames, the others go on, and the consumer sees what it sees when the service restarts (the bridges
exit on that, and their container's restart reconnects them). Recording does not pass through here.
"""
from __future__ import annotations

import array
import fcntl
import logging
import os
import socket
import struct
import termios
import threading
import time
from typing import Iterator, Optional

log = logging.getLogger(__name__)

SCAN_S = 0.5             # how often the connections are looked at while all is well ...
RECHECK_S = 0.25         # ... and while publishing is held back
SILENT_S = 5.0           # a consumer that read nothing for this long is taken for dead ...
CONFIRM_S = 1.0          # ... once it also held publishing back for this long (a slow one reads by then)
MAX_UNREAD_BYTES = 512 << 20   # frames one consumer may leave unread ...
MIN_UNREAD_FRAMES = 8          # ... but never fewer than this many
# What the kernel charges for one unread frame message: 768 bytes for GStreamer 1.24, twice that for
# 1.28, whose frames are therefore counted double: the limit comes at half the frames, never later.
_MESSAGE_BYTES = 768
_SOCKET_SHARE = 0.75     # of the send buffer; the rest takes the frames already queued before the sink


class _Seen:
    __slots__ = ("unread", "silent_since", "full_since")

    def __init__(self):
        self.unread = 0
        self.silent_since: Optional[float] = None
        self.full_since: Optional[float] = None


class TransportConsumers:
    """The connections to our own transport socket at `path`. `pins_frames`: an unread frame costs this
    process memory (unixfd); a shm area is allocated once and bounds itself."""

    def __init__(self, path: str, frame_bytes: int, *, pins_frames: bool):
        self._path = path
        self._frame_limit = (max(MIN_UNREAD_FRAMES, MAX_UNREAD_BYTES // max(1, frame_bytes)) * _MESSAGE_BYTES
                             if pins_frames else None)
        self._lock = threading.Lock()       # the feeder, and the main loop re-publishing a held frame
        self._seen: dict = {}               # socket inode -> _Seen
        self._scanned = float("-inf")
        self._held = False
        self._blocked_since: Optional[float] = None
        self.disconnected = 0

    def admit(self, blocked: bool = False) -> bool:
        """Ask before each publish. `blocked`: the endpoint's queue has no room, so this frame is lost
        already. False: do not publish it."""
        with self._lock:
            now = time.monotonic()
            if not blocked:
                self._blocked_since = None
            elif self._blocked_since is None:
                self._blocked_since = now
            if now - self._scanned >= (RECHECK_S if self._held or blocked else SCAN_S):
                self._scanned = now
                try:
                    self._scan(now)
                except OSError as e:   # no /proc, out of descriptors: publish as if nobody were watching
                    self._held = False
                    log.debug("could not look at the consumers of %s: %s", self._path, e)
            return not (self._held or blocked)

    def _scan(self, now: float) -> None:
        stuck = self._blocked_since is not None and now - self._blocked_since >= SILENT_S
        seen, held = {}, False
        for inode, conn in self._connections():
            with conn:
                unread = _unread(conn)
                c = self._seen.get(inode) or _Seen()
                if unread == 0:
                    c.silent_since = None
                elif c.silent_since is None or unread < c.unread:
                    c.silent_since = now
                c.unread = unread
                limit = conn.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF) * _SOCKET_SHARE
                if self._frame_limit is not None:
                    limit = min(limit, self._frame_limit)
                if unread < limit:
                    c.full_since = None
                elif c.full_since is None:
                    c.full_since = now
                # Nothing is sent while publishing is held back or the sink is stuck, so any reading at
                # all would have shown as a smaller backlog.
                silent = c.silent_since is not None and now - c.silent_since >= SILENT_S
                if silent and (stuck or (c.full_since is not None and now - c.full_since >= CONFIRM_S)):
                    self._disconnect(conn, now - c.silent_since)
                    continue
                held = held or c.full_since is not None
                seen[inode] = c
        if held and not self._held:
            log.warning("a consumer of %s is not keeping up; holding frames back from all of them until it "
                        "reads or is disconnected", self._path)
        self._seen, self._held = seen, held

    def _disconnect(self, conn: socket.socket, silent_s: float) -> None:
        self.disconnected += 1
        pid = _peer_pid(conn)
        log.error("disconnecting a consumer of %s%s: it is connected but has read nothing for %.0fs, and the "
                  "others get no frames meanwhile", self._path, f" (pid {pid})" if pid else "", silent_s)
        try:
            conn.shutdown(socket.SHUT_RDWR)
        except OSError as e:
            log.debug("shutting the connection down: %s", e)   # it left by itself in the meantime

    def _connections(self) -> Iterator[tuple]:
        """(inode, socket) per accepted connection. The sinks do not expose theirs, but they are this
        process's descriptors. Each is looked at through a duplicate, so one that is closed and reused
        while we look is judged by what the duplicate really is."""
        found = set()
        for name in os.listdir("/proc/self/fd"):
            try:
                if not os.readlink(f"/proc/self/fd/{name}").startswith("socket:"):
                    continue
                fd = os.dup(int(name))
            except OSError:
                continue   # closed since the listing
            try:
                inode = os.fstat(fd).st_ino
                conn = socket.socket(fileno=fd)
            except OSError:
                os.close(fd)
                continue
            try:
                ours = (inode not in found and conn.family == socket.AF_UNIX
                        and conn.getsockname() == self._path
                        and not conn.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN))
            except OSError:
                ours = False
            if ours:
                found.add(inode)
                yield inode, conn
            else:
                conn.close()


def _unread(conn: socket.socket) -> int:
    """What the kernel holds for the peer, in its own accounting (_MESSAGE_BYTES)."""
    n = array.array("i", [0])
    fcntl.ioctl(conn, termios.TIOCOUTQ, n)   # the same number as SIOCOUTQ
    return n[0]


def _peer_pid(conn: socket.socket) -> int:
    """0 when it cannot be named: a peer in another container."""
    try:
        return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
    except OSError:
        return 0
