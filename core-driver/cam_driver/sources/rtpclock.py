"""Is an RTSP camera's per-frame clock telling the truth? (pure Python; unit-tested without GStreamer)

rtspsrc turns a frame's RTP timestamp into wall-clock time using the camera's RTCP sender reports: each
report pairs an NTP time with the RTP timestamp of the same instant. That is only right when the camera
stamps its frames from the clock it reports on. Some do not. The SIYI ZR30 (LIVE555) advances a frame's
RTP timestamp by the NOMINAL frame interval of its H.264 header -- 1/30 s -- while it delivers 24.85
frames a second. Measured: the reports stay within 30 ms of true time, and the frame times fall behind
them by a sixth of a second every second -- 16.8 s after 100 s, without bound.

RtpClockCheck compares the two at every report: the camera's own "now" against the time stamped on the
frame that arrives next. An honest camera shows a constant lag (its encoder's latency); a wrong frame
clock shows a growing one. Reports and frames travel the same path, so network delay cancels out, and
so do a step or an offset of either wall clock: this is the camera checked against itself.
"""
from __future__ import annotations

import struct
from typing import Optional

NTP_EPOCH_OFFSET_NS = 2208988800 * 1_000_000_000   # 1900-01-01 (NTP) -> 1970-01-01 (Unix)

_RTCP_SR = 200


def sender_report_unix_ns(packet: bytes) -> Optional[int]:
    """The Unix time (ns) in the RTCP sender report that starts `packet`; None if it is not one. RFC
    3550 6.4.1: a report comes first in its compound packet, NTP time at byte 8. A sender without a
    wall clock may report zero, which says nothing."""
    if len(packet) < 20 or packet[0] >> 6 != 2 or packet[1] != _RTCP_SR:
        return None
    sec, frac = struct.unpack_from("!II", packet, 8)
    if not sec:
        return None
    return sec * 1_000_000_000 + ((frac * 1_000_000_000) >> 32) - NTP_EPOCH_OFFSET_NS


class RtpClockCheck:
    """Feed it every report and every frame. `trusted` turns true at the second comparison that agrees with
    the first (some 5-10 s in: cameras report every ~5 s), so a camera like that one is found out before
    a single frame has carried its time. `error_ns` is set, for good, once the two disagree; a small rate
    error takes until then to show.

    LIMIT_NS is how far the lag may move from the smallest seen. It has to clear a frame interval plus
    encoder jitter, and it bounds how wrong a stamp can get before the caller stops using them.
    A report whose neighbourhood holds a gap in the frames is skipped: after a stall the backlog
    arrives with old, correct stamps, which is a lag but not a clock error."""

    LIMIT_NS = 400_000_000
    MAX_GAP_NS = 1_000_000_000

    def __init__(self):
        self.error_ns: Optional[int] = None
        self._proven = False
        self._best: Optional[int] = None      # the lag of smallest magnitude so far
        self.restart()

    def restart(self) -> None:
        """A new RTSP session: its reports and frames start over. The verdict, either way, stands: it is a
        property of the camera."""
        self._report = None                   # (unix_ns, monotonic_ns) not yet compared
        self._last_frame: Optional[int] = None
        self._gap = False
        self._best = None

    @property
    def trusted(self) -> bool:
        return self._proven and self.error_ns is None

    def report(self, unix_ns: int, mono_ns: int) -> None:
        self._report = (unix_ns, mono_ns)

    def frame(self, capture_ns: int, mono_ns: int) -> bool:
        """One frame's camera time and arrival. True exactly once: when the clock is found wrong."""
        if self._last_frame is not None and mono_ns - self._last_frame > self.MAX_GAP_NS:
            self._gap = True
        self._last_frame = mono_ns
        report, self._report = self._report, None
        if report is None or self.error_ns is not None:
            return False
        gap, self._gap = self._gap, False
        if gap:
            return False
        lag = report[0] + (mono_ns - report[1]) - capture_ns
        first = self._best is None
        if first or abs(lag) < abs(self._best):
            self._best = lag
        if abs(lag - self._best) <= self.LIMIT_NS:
            self._proven = self._proven or not first
            return False
        self.error_ns = lag - self._best
        return True


class ClockHandover:
    """Takes frame stamps from arrival time to the camera's time, and back, without a step.

    The two differ by the camera's latency plus whatever its clock is off by. Changing from one to the other
    between two frames of a recording puts that difference into it: backwards, and export refuses the file
    and replay bursts; forwards, and replay sits out the gap. So the stamp moves over by at most RATE of the
    time that passes (0.15 s takes 1.5 s) and cannot run backwards. Until it is there it is neither clock's
    reading, and the caller labels it a host stamp.

    A camera more than NEAR_NS from the host is not on the host's time at all. It is left alone unless
    `force`d, which does step."""

    RATE = 0.1
    NEAR_NS = 1_000_000_000

    def __init__(self):
        self.on_camera = False
        self.offset_ns: Optional[int] = None  # camera minus host at the last frame that had both
        self._shift = 0                       # what is added to arrival time now
        self._last: Optional[int] = None

    @property
    def far(self) -> bool:
        return self.offset_ns is not None and abs(self.offset_ns) > self.NEAR_NS

    def stamp(self, camera_ns: Optional[int], now_ns: int, mono_ns: int, *, usable: bool = True,
              force: bool = False) -> int:
        """The stamp for a frame that arrived at now_ns / mono_ns. camera_ns None: this frame has no camera
        time (a new RTSP session, before its first report). not usable: it has one that is known wrong."""
        first, elapsed = self._last is None, mono_ns - (self._last or mono_ns)
        self._last = mono_ns
        if camera_ns is None:                 # stay on the timeline we were on
            self.on_camera = False
            return now_ns + self._shift
        self.offset_ns = camera_ns - now_ns if usable else None
        if usable and (self.on_camera or force):
            self.on_camera, self._shift = True, self.offset_ns
            return camera_ns
        target = self.offset_ns if usable and not self.far else 0
        move, most = target - self._shift, int(self.RATE * elapsed)
        self.on_camera = usable and not self.far and (first or abs(move) <= most)
        self._shift = target if self.on_camera else self._shift + max(-most, min(most, move))
        return now_ns + self._shift
