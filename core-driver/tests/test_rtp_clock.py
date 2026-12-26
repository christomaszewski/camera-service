"""The RTP frame clock against the camera's own sender reports (sources/rtpclock.py). No GStreamer.

Run: python3 core-driver/tests/test_rtp_clock.py
"""
import os
import struct
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from cam_driver.sources.rtpclock import NTP_EPOCH_OFFSET_NS, ClockHandover, RtpClockCheck, sender_report_unix_ns

S = 1_000_000_000
T0 = 1_798_265_900 * S


def _run(seconds, *, fps=24.85, stamp_rate=1.0, clock_offset=0, latency=lambda t: 0, report_every=5.0,
         stall=None, clock_step=None):
    """Simulate a camera; returns (seconds until the verdict or None, worst stamp error by then)."""
    chk, worst, next_report = RtpClockCheck(), 0.0, 1.0
    events = []
    n = 0
    while n / fps < seconds:
        t = n / fps
        n += 1
        shift = clock_step[1] if clock_step and t >= clock_step[0] else 0.0
        cap = t * stamp_rate + shift
        arrive = t + latency(t)
        if stall and stall[0] <= t < stall[0] + stall[1]:
            arrive = stall[0] + stall[1] + (t - stall[0]) * 0.01     # the backlog arrives in a burst
        events.append((arrive, 1, cap, t))
    while next_report < seconds:
        shift = clock_step[1] if clock_step and next_report >= clock_step[0] else 0.0
        at = next_report + latency(next_report)
        if stall and stall[0] <= next_report < stall[0] + stall[1]:
            at = stall[0] + stall[1] + (next_report - stall[0]) * 0.01
        events.append((at, 0, next_report + shift, next_report))
        next_report += report_every
    for arrive, kind, cam, true in sorted(events):
        mono = int(arrive * S) + 7 * S
        cam_ns = T0 + clock_offset + int(cam * S)
        if kind == 0:
            chk.report(cam_ns, mono)
            continue
        worst = max(worst, abs(cam - true) if not clock_step else 0)
        if chk.frame(cam_ns, mono):
            return arrive, worst
    return None, worst


def test_nominal_rate_stamps_are_caught_within_two_reports():
    # The ZR30: 1/30 s per frame at 24.85 fps.
    at, worst = _run(60, stamp_rate=24.85 / 30)
    assert at is not None and at < 7, at
    assert worst < 1.2


def test_a_camera_is_trusted_only_after_two_reports_agree():
    def trusted_from(chk, rate, seconds=20, fps=25):
        for n in range(seconds * fps):
            now = n * S // fps
            if n and n % (5 * fps) == 0:
                chk.report(T0 + now, now)
            chk.frame(T0 + int(now * rate) - S // 10, now)
            if chk.trusted:
                return n // fps
    chk = RtpClockCheck()
    assert trusted_from(chk, 1.0) == 10
    chk.restart()
    assert chk.trusted, "a reconnect does not start it over"
    bad = RtpClockCheck()
    assert trusted_from(bad, 24.85 / 30) is None and bad.error_ns, "found out before it was ever used"


def test_a_fast_frame_clock_is_caught_too():
    assert _run(60, fps=30, stamp_rate=30 / 25)[0] is not None


def test_a_small_rate_error_is_caught_before_it_reaches_half_a_second():
    at, worst = _run(900, stamp_rate=0.999)          # 29.97 delivered as 30
    assert at is not None and worst < 0.5


def test_an_honest_camera_is_never_accused():
    assert _run(600)[0] is None
    assert _run(600, clock_offset=-3 * 3600 * S)[0] is None, "a clock hours off is an offset, not a rate"
    assert _run(600, clock_step=(200, 5000.0))[0] is None, "the camera's clock getting set mid-stream"


def test_network_delay_is_not_a_clock_error():
    # A congested TCP link falls behind steadily; reports ride the same connection.
    assert _run(120, latency=lambda t: min(3.0, t * 0.05))[0] is None
    assert _run(120, stall=(30, 6.0))[0] is None     # the ZR30's ~6 s output gaps


def test_the_verdict_survives_a_reconnect():
    chk = RtpClockCheck()
    chk.error_ns = 5
    chk.restart()
    assert chk.error_ns == 5
    chk.report(T0, 0)
    assert chk.frame(T0 - 9 * S, 1) is False, "reported once only"


def test_sender_report_parsing():
    unix = T0 + 250_000_000
    ntp = unix + NTP_EPOCH_OFFSET_NS
    sr = struct.pack("!BBHIIIIII", 0x80, 200, 6, 0xABCD, ntp // S, ((ntp % S) << 32) // S, 1, 2, 3)
    assert abs(sender_report_unix_ns(sr + b"\x81\xca\x00\x00") - unix) <= 1, "compound packet, SR first"
    assert sender_report_unix_ns(b"\x80\xc9" + sr[2:]) is None, "a receiver report"
    assert sender_report_unix_ns(sr[:16]) is None and sender_report_unix_ns(b"") is None
    assert sender_report_unix_ns(sr[:8] + bytes(8) + sr[16:]) is None, "no wall clock"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            print("ok", name)


def test_the_handover_waits_out_a_session_without_reports():
    """A reconnect: no camera time until the new session's first report. Stay on the camera's timeline, as a
    host stamp, instead of going back to arrival and over again."""
    h, now = ClockHandover(), 0
    h.stamp(-200_000_000, 0, 0)
    assert h.on_camera, "the first stamp of all has nothing to be continuous with"
    got = []
    for i in range(1, 100):
        now = i * 40_000_000
        got.append((h.stamp(None if i < 50 else now - 200_000_000, now, now) - now, h.on_camera))
    assert {shift for shift, _on in got} == {-200_000_000}
    assert [on for _shift, on in got] == [False] * 49 + [True] * 50
