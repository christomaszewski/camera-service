#!/usr/bin/env bash
# Headless RTSP round-trip (no real camera): a local MJPEG-over-RTSP server + the RtspSource.
# Proves the encoded dual-output for a NETWORK source -- stream-copy record + decode for consumers
# -- AND the RTCP->NTP timestamp provenance (per-frame, via the sidecar CSV: transport-agnostic).
#
# Image selects the userspace generation (the NTP meta is gst>=1.24 / JP7):
#   CAM_DEV_IMAGE=cam-dev      (default) gst 1.20 / JP6  -> arrival timestamps  (source=system)
#   CAM_DEV_IMAGE=cam-dev-jp7            gst 1.24 / JP7  -> camera wall-clock    (source=rtp_ntp)
#
# Prereq:  docker build -f core-driver/Dockerfile.dev -t cam-dev .
#          docker build -f core-driver/Dockerfile.dev --target distro --build-arg BASE=ubuntu:24.04 -t cam-dev-jp7 .
# Run from the repo root:  ./core-driver/tools/rtsp_test.sh        (or CAM_DEV_IMAGE=cam-dev-jp7 ...)
set -euo pipefail
IMG="${CAM_DEV_IMAGE:-cam-dev}"
echo "### image=$IMG ###"

docker run --rm -v "$PWD/core-driver:/app" "$IMG" bash -c '
  set -e
  mkdir -p /data/recordings /tmp/cam
  echo "=== gst $(gst-inspect-1.0 --version | grep -oE "[0-9]+\.[0-9]+\.[0-9]+" | head -1); start fake RTSP server (MJPEG 512x512) ==="
  python3 tools/fake_rtsp_server.py 512 512 25 >/tmp/rtsp.log 2>&1 &
  SRV=$!; sleep 2; head -1 /tmp/rtsp.log
  echo "=== RtspSource: dual-output (stream-copy record + decode for consumers) + RTCP->NTP provenance ==="
  python3 main.py -c config/rtsp-fake.yaml >/tmp/core.log 2>&1 &
  CORE=$!; sleep 18      # camera time is used once two sender reports (~5 s apart) agree
  kill -INT "$CORE"; wait "$CORE" 2>/dev/null || true; kill "$SRV" 2>/dev/null || true
  export GST_MINOR=$(gst-inspect-1.0 --version | grep -oE "[0-9]+\.[0-9]+" | head -1 | cut -d. -f2)
  grep -iE "rtsp decode branch|rtsp: RTCP|rtsp: no add-reference|transport endpoint|recorder: stream-copy" /tmp/core.log | head -5
  grep -q "recorder: stream-copy" /tmp/core.log || { echo "FAIL: rtsp source did not stream-copy"; exit 1; }
  echo "-- per-frame timestamp provenance (sidecar CSV; works on either transport) --"
  python3 - <<PY
import csv, collections, glob, os, sys
paths = glob.glob("/data/recordings/rtspmjpeg-*.csv")
if not paths:
    sys.exit("FAIL: no sidecar CSV written")
rows=list(csv.DictReader(open(paths[0])))
if not rows:
    sys.exit("FAIL: sidecar CSV has no frame rows")
dist=collections.Counter(r["source"] for r in rows)
print("   frames=%d  provenance=%s" % (len(rows), dict(dist)))
ntp=[int(r["timestamp_ns"]) for r in rows if r["source"]=="rtp_ntp"]
if ntp:
    d=[(ntp[i+1]-ntp[i])/1e6 for i in range(len(ntp)-1)]
    unix_ok = 1.6e18 < ntp[0] < 2.0e18   # plausible Unix-epoch ns (~2020..2033) => NTP->Unix conv correct
    print("   rtp_ntp: %d frames, inter-frame ms min/max=%.1f/%.1f (=frame interval), unix-epoch-ok=%s"
          % (len(ntp), min(d), max(d), unix_ok))
    if not unix_ok:
        sys.exit("FAIL: rtp_ntp timestamps are not plausible Unix-epoch ns (NTP conversion broken)")
    print("   => NTP wall-clock provenance WORKING")
elif int(os.environ["GST_MINOR"]) >= 24:
    sys.exit("FAIL: gst>=1.24 but no frame ever carried the camera time")
else:
    print("   => arrival-only (system): expected on gst<1.24 (no add-reference-timestamp-meta)")
PY
  echo "-- recording is STREAM-COPIED MJPEG (demuxes image/jpeg + decodes; NOT re-encoded) --"
  M=$(ls /data/recordings/rtspmjpeg-*-00000.mkv) || { echo "FAIL: no recording segment"; exit 1; }
  gst-launch-1.0 -v filesrc location="$M" ! matroskademux ! jpegdec ! fakesink >/tmp/decode.log 2>&1 \
    || { echo "FAIL: mkv decode errored"; tail -5 /tmp/decode.log; exit 1; }
  grep -q "image/jpeg" /tmp/decode.log || { echo "FAIL: recording is not MJPEG (stream-copy broken)"; exit 1; }
  grep -qi "got eos" /tmp/decode.log || { echo "FAIL: decode never reached EOS"; exit 1; }
  echo "stream-copy MJPEG decode OK"
'
echo "PASS: rtsp_test"
