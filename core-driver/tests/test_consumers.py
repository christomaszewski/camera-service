"""Which consumer of a transport socket is held responsible, on bare sockets: the sinks' framing does
not matter here, only what the kernel says a peer has left unread. The real sinks are covered by
test_unresponsive.py."""
import socket
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pytest

from cam_driver import consumers
from cam_driver.consumers import TransportConsumers

MESSAGE = b"m" * 100


class _Endpoint:
    """The sink's side of the socket: accepts, and sends one message per published frame."""

    def __init__(self, path):
        self.path = str(path)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.listener.bind(self.path)
        self.listener.listen()
        self.accepted, self.peers = [], []
        self.would_have_blocked = False

    def join(self):
        peer = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        peer.connect(self.path)
        peer.setblocking(False)
        self.accepted.append(self.listener.accept()[0])
        self.peers.append(peer)
        return peer

    def send(self):
        for conn in list(self.accepted):
            try:
                conn.send(MESSAGE, socket.MSG_DONTWAIT)
            except BlockingIOError:
                self.would_have_blocked = True      # unixfdsink waits here, holding its lock
            except OSError:      # shut down by the guard: what the sinks take for a client that left
                conn.close()
                self.accepted.remove(conn)

    def close(self):
        for s in (self.listener, *self.accepted, *self.peers):
            s.close()


@pytest.fixture
def endpoint(tmp_path, monkeypatch):
    for name, value in dict(SCAN_S=.02, RECHECK_S=.01, SILENT_S=.4, CONFIRM_S=.1).items():
        monkeypatch.setattr(consumers, name, value)
    ep = _Endpoint(tmp_path / "frames")
    yield ep
    ep.close()


def _publish(ep, guard, seconds, *, readers=(), read_every=1, blocked=False):
    """Publish for a while; the readers take what is there. Returns admitted flags, in order."""
    admitted, end, n = [], time.monotonic() + seconds, 0
    while time.monotonic() < end:
        ok = guard.admit(blocked)
        admitted.append(ok)
        if ok:
            ep.send()
        n += 1
        if n % read_every == 0:
            for r in readers:
                try:
                    r.recv(len(MESSAGE) if read_every > 1 else 1 << 20)
                except BlockingIOError:
                    pass
        time.sleep(.002)
    return admitted


def _left(peer):
    """True when the other side has shut this connection down."""
    while True:
        try:
            if not peer.recv(1 << 20):
                return True
        except BlockingIOError:
            return False


def test_the_one_that_never_reads_is_cut_off_and_the_other_goes_on(endpoint):
    reader, silent = endpoint.join(), endpoint.join()
    guard = TransportConsumers(endpoint.path, 40 << 20, pins_frames=True)   # 12 frames may be unread
    admitted = _publish(endpoint, guard, 1.2, readers=[reader])
    held = admitted.index(False)
    assert 10 <= held <= 40, "frames are held back long before the socket buffer is full"
    assert guard.disconnected == 1 and _left(silent) and not _left(reader)
    assert all(admitted[-50:]), "publishing resumes for the others"


def test_a_slow_consumer_holds_frames_back_but_is_not_disconnected(endpoint):
    slow = endpoint.join()
    guard = TransportConsumers(endpoint.path, 40 << 20, pins_frames=True)
    admitted = _publish(endpoint, guard, 1.2, readers=[slow], read_every=10)
    assert False in admitted and True in admitted[-100:], "it gets frames as fast as it takes them"
    assert guard.disconnected == 0 and not _left(slow)


def test_a_silent_consumer_that_holds_nobody_up_is_left_alone(endpoint):
    # Paused in a debugger on a small stream: nothing is short yet, so nothing is done about it.
    reader, silent = endpoint.join(), endpoint.join()
    guard = TransportConsumers(endpoint.path, 1000, pins_frames=True)
    for _ in range(5):
        assert guard.admit()
        endpoint.send()
    time.sleep(.6)
    assert guard.admit() and guard.disconnected == 0 and not _left(silent)


def test_small_frames_are_held_back_before_the_socket_buffer_is_full(endpoint, monkeypatch):
    # Past that, the sink blocks in send() with its lock held, which is what must never happen.
    monkeypatch.setattr(consumers, "SILENT_S", 60)
    monkeypatch.setattr(consumers, "SCAN_S", 0)
    monkeypatch.setattr(consumers, "RECHECK_S", 0)
    silent = endpoint.join()
    guard = TransportConsumers(endpoint.path, 1000, pins_frames=True)
    admitted = []
    for _ in range(400):
        admitted.append(guard.admit())
        if admitted[-1]:
            endpoint.send()
    room = endpoint.listener.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF)
    assert not any(admitted[-20:]) and not _left(silent)
    assert not endpoint.would_have_blocked
    assert .7 * room < admitted.count(True) * consumers._MESSAGE_BYTES < .95 * room


def test_a_stuck_sink_is_blamed_on_the_consumer_with_a_backlog(endpoint):
    # shmsink: the shared area is full, so its queue takes nothing although little is unread.
    reader, silent = endpoint.join(), endpoint.join()
    guard = TransportConsumers(endpoint.path, 1000, pins_frames=False)
    _publish(endpoint, guard, .05, readers=[reader])
    assert not any(_publish(endpoint, guard, .7, readers=[reader], blocked=True))
    assert guard.disconnected == 1 and _left(silent) and not _left(reader)
    assert guard.admit(), "once the sink takes frames again they are published"


def test_no_consumers_and_other_sockets_are_ignored(endpoint, tmp_path):
    other = _Endpoint(tmp_path / "other")
    try:
        other.join()
        for _ in range(100):
            other.send()
        guard = TransportConsumers(endpoint.path, 100 << 20, pins_frames=True)
        assert all(_publish(endpoint, guard, .7)) and guard.disconnected == 0
        assert len(other.accepted) == 1 and not _left(other.peers[0])
    finally:
        other.close()
