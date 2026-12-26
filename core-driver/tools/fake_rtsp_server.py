#!/usr/bin/env python3
"""Tiny RTSP server for tests -- serves videotestsrc over RTP at rtsp://0.0.0.0:<port>/test. No
camera/hardware; lets the tests and rtsp_test.sh exercise the RtspSource end to end. Needs
gir1.2-gst-rtsp-server-1.0 (in the cam-dev image); --codec h264 also needs x264enc.

Usage: python3 fake_rtsp_server.py [width] [height] [fps] [options]

The options are the habits of real cameras that have broken this service:
  --audio            an audio stream, listed BEFORE the video
  --user/--password  a login (digest)
  --gop N            a keyframe every N frames (h264); 0 = only the first, then rolling intra refresh
  --nominal-fps N    stamp frames 1/N s apart while delivering `fps` (SIYI ZR30: 30 against 24.85)
  --bframes          (h264) reordered frames
"""
import argparse

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstRtsp", "1.0")
gi.require_version("GstRtspServer", "1.0")
from gi.repository import GLib, Gst, GstRtsp, GstRtspServer

ap = argparse.ArgumentParser()
ap.add_argument("width", nargs="?", type=int, default=512)
ap.add_argument("height", nargs="?", type=int, default=512)
ap.add_argument("fps", nargs="?", type=int, default=25)
ap.add_argument("--port", default="8554")
ap.add_argument("--codec", choices=("mjpeg", "h264"), default="mjpeg")
ap.add_argument("--gop", type=int, default=25)
ap.add_argument("--kbps", type=int, default=1000)
ap.add_argument("--bframes", action="store_true")
ap.add_argument("--profile", default="main")
ap.add_argument("--audio", action="store_true")
ap.add_argument("--user", default="")
ap.add_argument("--password", default="")
ap.add_argument("--nominal-fps", type=float, default=0)
a = ap.parse_args()

# format=I420 is REQUIRED: videotestsrc's default sampling makes jpegenc emit a JPEG whose SOF
# rtpjpegpay can't parse ("Invalid component" -> no RTP, DESCRIBE hangs). 4:2:0 (RFC2435 type 1) works.
video = f"videotestsrc is-live=true ! video/x-raw,format=I420,width={a.width},height={a.height},framerate={a.fps}/1 ! "
n = 1 if a.audio else 0
if a.codec == "h264":
    video += (f"x264enc speed-preset=ultrafast bitrate={a.kbps} key-int-max={a.gop or 25} "
              + ("" if a.gop else "intra-refresh=true ")
              + ("bframes=2 b-adapt=false " if a.bframes else "tune=zerolatency ")
              + f"! video/x-h264,profile={a.profile} ! rtph264pay name=pay{n} pt=96 config-interval=0")
else:
    video += f"jpegenc ! rtpjpegpay name=pay{n} pt=96"
audio = "audiotestsrc is-live=true ! audioconvert ! alawenc ! rtppcmapay name=pay0 pt=8 " if a.audio else ""

Gst.init(None)
server = GstRtspServer.RTSPServer()
server.set_service(a.port)
factory = GstRtspServer.RTSPMediaFactory()
factory.set_launch(f"( {audio}{video} )")
factory.set_shared(True)

if a.nominal_fps:
    def on_configure(_factory, media):
        count = [0, None]

        def restamp(_pad, info):
            buf = info.get_buffer()
            if count[1] is None:
                count[1] = buf.pts
            buf.pts = count[1] + int(count[0] * Gst.SECOND / a.nominal_fps)
            count[0] += 1
            return Gst.PadProbeReturn.OK
        pay = media.get_element().get_by_name(f"pay{n}")
        pay.get_static_pad("sink").add_probe(Gst.PadProbeType.BUFFER, restamp)
    factory.connect("media-configure", on_configure)

if a.user:
    auth = GstRtspServer.RTSPAuth()
    token = GstRtspServer.RTSPToken()
    token.set_string("media.factory.role", "user")
    auth.set_supported_methods(GstRtsp.RTSPAuthMethod.DIGEST)
    auth.add_digest(a.user, a.password, token)
    server.set_auth(auth)
    factory.add_role_from_structure(Gst.Structure.from_string(
        "user, media.factory.access=(boolean)true, media.factory.construct=(boolean)true")[0])

server.get_mount_points().add_factory("/test", factory)
server.attach(None)
print(f"fake RTSP server up: rtsp://127.0.0.1:{a.port}/test ({a.codec} {a.width}x{a.height}@{a.fps})", flush=True)
GLib.MainLoop().run()
