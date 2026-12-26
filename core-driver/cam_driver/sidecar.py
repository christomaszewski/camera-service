"""Threaded sidecar writer: per-frame CSV + a JSON header describing the recording.

The CSV is written from a background thread so the capture/feed callback never
blocks on disk I/O. The JSON header captures everything post-processing needs to
turn (CSV + video file) back into absolute, per-frame timestamps and original
pixels: the absolute base timestamp, the time-base source, pixel format, Bayer
pattern, tick frequency, geometry, and the PTS convention.

Join key: each CSV row carries both the camera ``frame_id`` and the ``pts_ns``
used in the video file. Recorded frames are matched to rows by PTS (monotonic,
preserved by Matroska); ``frame_id`` continuity reveals dropped frames.
"""
from __future__ import annotations

import csv
import json
import logging
import os
import queue
import threading
from dataclasses import asdict, dataclass
from typing import Optional

from .timestamps import FrameStamp

log = logging.getLogger(__name__)

# timestamp_ns = the chosen source's value; chunk_ns / camera_ns / system_ns are
# logged side-by-side every frame so the PTP-vs-arrival comparison is always available.
CSV_FIELDS = ["frame_id", "pts_ns", "timestamp_ns", "source", "chunk_ns", "camera_ns", "system_ns"]
_SENTINEL = None


@dataclass
class SidecarHeader:
    created_unix_s: float
    base_timestamp_ns: int            # absolute ts of the PTS==0 reference frame
    timestamp_source: str             # ptp_chunk | camera | system
    ptp_synced: bool                  # True if the chunk timestamp is PTP-disciplined wall-clock
    pixel_format: str                 # raw Aravis pixel format string (authoritative)
    bayer_pattern: Optional[str]      # e.g. rggb, or None for mono/color
    bits_per_pixel: int
    width: int
    height: int
    tick_frequency_hz: int            # GevTimestampTickFrequency (1e9 under PTP)
    # How recorded frames are arranged: off = the raw mosaic; plain/green_diff/rct = CFA-tiled into 4
    # quadrant sub-planes (+ optional colour transform). Anything but 'off' means playback must un-tile
    # with cam_driver.bayer_tile.untile_cfa(..., mode=cfa_tile_mode, pattern=bayer_pattern) before demosaicing.
    cfa_tile_mode: str = "off"
    pts_convention: str = "pts_ns = timestamp_ns - base_timestamp_ns"
    absolute_time: str = "absolute_ns = pts_ns + base_timestamp_ns (epoch per timestamp_source)"
    # A process records in SESSIONS (lifecycle activate/deactivate), each with its own prefix and
    # sidecar. base_timestamp_ns stays the PROCESS base so pts_convention holds across sessions: a
    # session opened later simply starts at a larger pts_ns (first_pts_ns). pts_offset_ns is a
    # session-local rebase applied before the muxer, 0 unless a platform needed it.
    session_index: int = 0
    session_prefix: str = ""
    first_pts_ns: int = 0
    first_frame_id: int = 0
    first_timestamp_ns: int = 0
    pts_offset_ns: int = 0
    # Provenance for a RE-RECORDED replay (sources/replay.py): the session prefixes the frames were
    # played back from, in timeline order, and the timeline zero they were released against. Absent
    # (None) for a live capture.
    replay_of: Optional[list] = None
    replay_epoch_unix_ns: Optional[int] = None
    replay_proxies: Optional[list] = None  # portable source/profile lineage when replay used proxies
    # Resolved recorder, after depth/availability fallbacks. None on older recordings.
    recording_encoder: Optional[str] = None
    # Loss introduced by THIS encode; not a claim about original sensor/source fidelity.
    # None for stream-copy or unknown (the delivered bitstream may already be lossy).
    recording_lossy: Optional[bool] = None
    # Colorimetry pinned on the YUV container a mono/Bayer plane rode in (hw-hevc / x265 lossless;
    # formats.LUMA_COLORIMETRY). Decoders re-assert it so the plane comes back verbatim. None = no YUV
    # conversion (ffv1, stream-copy, colour), or a recording made before the pin existed (taller
    # than 576 rows, such a recording's luma is a few codes off).
    recording_colorimetry: Optional[str] = None
    # How the plane reached the hardware lossless encoder: "nv12" (built by the feeder, upsampled to
    # NV24 by the VIC) or "videoconvert" (NV24 built on the CPU). The bitstream and the way to read it
    # are the same; this is provenance, kept so a recording can be traced to the path that made it.
    # None for every other encoder and for recordings made before the field existed.
    recording_feed: Optional[str] = None
    # How a 16-bit frame is stored: off = as it is; fold = split into high and low bytes side by side
    # in an 8-bit frame of 2*width x height (cam_driver.gray16_split), which is what the video track
    # then holds while width / pixel_format / bits_per_pixel above keep describing the SOURCE frame.
    # Anything but 'off' means a reader must join the halves: gray16_split.join(frame, width, height,
    # big_endian = pixel_format is GRAY16_BE).
    gray16_split_mode: str = "off"
    recording_settings: Optional[dict] = None
    recording_settings_file: Optional[str] = None


class SidecarWriter:
    def __init__(self, path_base: str):
        # path_base e.g. /data/recordings/cam  ->  cam.csv + cam.json
        self._csv_path = path_base + ".csv"
        self._json_path = path_base + ".json"
        self._q: "queue.Queue[Optional[tuple]]" = queue.Queue(maxsize=20000)
        self._thread = threading.Thread(target=self._run, name="sidecar-writer", daemon=True)
        self._started = False
        self._dropped = 0
        self._failed = False    # writer thread died on an I/O error (see _run)

    @property
    def csv_path(self) -> str:
        return self._csv_path

    @property
    def json_path(self) -> str:
        return self._json_path

    def write_header(self, header: SidecarHeader) -> None:
        os.makedirs(os.path.dirname(self._json_path) or ".", exist_ok=True)
        self._write_json(asdict(header))
        log.info("wrote sidecar header %s", self._json_path)

    def _write_json(self, data: dict, *, sync: bool = False) -> None:
        """Replace the JSON in one step. Written in place, a disk that is full at close (often what
        ended the session) left an empty file where the header had been, and with it went the time base
        and pixel format needed to read the recording. `sync` is not for the feed thread."""
        tmp = self._json_path + ".tmp"
        try:
            with open(tmp, "w") as f:
                json.dump(data, f, indent=2)
                if sync:
                    f.flush()
                    os.fsync(f.fileno())
            os.replace(tmp, self._json_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def write_summary(self, summary: dict, extra: Optional[dict] = None) -> None:
        """Merge a final summary (the drop counters, plus any `extra` top-level attestation such as
        the recording session's own counters) into the JSON sidecar on stop, so the recording's
        metadata attests how faithful the log is to what was received."""
        try:
            data = {}
            if os.path.exists(self._json_path):
                with open(self._json_path) as f:
                    data = json.load(f)
            data["drops"] = summary
            if extra:
                data.update(extra)
            if self._failed:
                # Self-attesting: the CSV is truncated, so a consumer must not read a missing
                # frame_id as "this frame was never captured".
                data["sidecar_csv_failed"] = True
            self._write_json(data, sync=True)
            log.info("wrote sidecar drop summary: %s", summary)
        except (OSError, ValueError) as e:
            log.warning("could not write the closing summary into %s (what it held before is unchanged): %s",
                        self._json_path, e)

    def start(self) -> None:
        os.makedirs(os.path.dirname(self._csv_path) or ".", exist_ok=True)
        self._thread.start()
        self._started = True
        log.info("sidecar CSV -> %s", self._csv_path)

    def add(self, stamp: FrameStamp, pts_ns: int) -> None:
        if not self._started or self._failed:
            return   # no consumer left; enqueueing would just fill the queue and stall stop()
        row = (stamp.frame_id, pts_ns, stamp.timestamp_ns, stamp.source.value,
               "" if stamp.chunk_ns is None else stamp.chunk_ns, stamp.camera_ns, stamp.system_ns)
        try:
            self._q.put_nowait(row)
        except queue.Full:
            self._dropped += 1
            if self._dropped % 100 == 1:
                log.warning("sidecar queue full; dropped %d CSV row(s) so far", self._dropped)

    def _run(self) -> None:
        n = 0
        try:
            with open(self._csv_path, "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(CSV_FIELDS)
                while True:
                    row = self._q.get()
                    if row is _SENTINEL:
                        break
                    w.writerow(row)
                    n += 1
                    if n % 100 == 0:
                        f.flush()
                f.flush()
        except OSError as e:
            # Disk full, read-only mount, device gone. This thread used to have no handler at all:
            # it died silently, the bounded queue filled, and stop()'s untimed put() then blocked the
            # MAIN thread forever against a consumer that no longer existed -- the container hung
            # until SIGKILL. With recording disabled there isn't even a GStreamer bus ERROR to fail
            # the run fast instead. Mark failed BEFORE draining so add() stops enqueueing, then drain
            # so nothing already past that check can wait on us.
            self._failed = True
            log.error("sidecar CSV writer failed after %d row(s): %s -- per-frame timestamps for the "
                      "rest of this run are lost (capture and recording continue)", n, e)
            self._drain()
            return
        log.info("sidecar CSV writer stopped (%d rows, %d dropped)", n, self._dropped)

    def _drain(self) -> None:
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                return

    def stop(self) -> None:
        if not self._started:
            return
        try:
            # Bounded: if the writer is gone the queue may be full, and an untimed put() here is a
            # deadlock on the shutdown path.
            self._q.put(_SENTINEL, timeout=1.0)
        except queue.Full:
            pass
        self._thread.join(timeout=5)
        if self._thread.is_alive():
            log.warning("sidecar writer did not stop within 5s; ~%d row(s) may be missing from %s",
                        self._q.qsize(), self._csv_path)
        self._started = False
