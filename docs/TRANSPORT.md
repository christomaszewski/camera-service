# Same-host frame transport — output endpoints and the shm input

The core moves frames between processes on one host over GStreamer's shared-memory elements. This
document is the contract for both directions: the **output** endpoints every plugin reads (the
bridges), and the **input** a `camera.type: shm` instance reads from any other process — a
simulator's render, a point-cloud preview, another instance's raw endpoint. The wire format itself
lives in [`core-driver/cam_driver/transport.py`](../core-driver/cam_driver/transport.py) (the 36-byte
`FrameHeader`, `application/x-cam-frame`); this page is about who owns what and what happens when
the other side goes away.

## Output (the core writes, plugins read)

| Endpoint | Socket (default) | Caps | Carries |
|---|---|---|---|
| plugin transport, JP6 | `/tmp/cam/frames` | `application/x-cam-frame` | header (timestamp, frame id, geometry, provenance) + pixels |
| plugin transport, JP7 | `/tmp/cam/unixfd` | native `video/x-raw` over `unixfdsink` | caps on the socket; frame id in `.offset`, capture time in `.offset_end` |
| raw endpoint (optional) | `/tmp/cam/raw` | `video/x-raw` | pixels only |

A `unixfd` buffer's PTS is the time it was published, on the clock both processes share: a consumer
drops what is stamped before its own start (`unixfdsrc` from GStreamer 1.28.10 on). It is for playout;
the capture time is in `.offset_end`.

**Rows** are laid out as GStreamer lays out a `video/x-raw` frame of that format and size, on all three
endpoints: each row padded to a multiple of 4 bytes (chroma rows of a planar format by their own width).
Most widths need no padding. Where one does (8-bit at 1626, I420 at 854, 16-bit at 641) a consumer must
use the padded stride. Versions up to v1.14.2 sent the frames of GigE, pcap and header-framed shm cameras
without padding, so a GStreamer consumer saw a sheared picture at those widths. The bridges of this
repository tell the two apart by the size of the frame; those of v1.14.2 and older take every frame to be
unpadded. **At such a width, update the core and its bridges together.**

**Colorimetry** says how a YUV frame becomes RGB: limited or full range, BT.601 or BT.709. The core passes
on what the decoder read in the stream: in the caps on `unixfd`, in the header's `colorimetry` field on
`/tmp/cam/frames` (range in bits 0-1, matrix in 2-4, transfer in 5-9, primaries in 10-13, in GStreamer's
numbers; this field was `reserved`, always 0, so older readers are not affected). It is left out, or 0,
when the source does not say, which is always so for grey, Bayer and RGB cameras. A consumer then assumes
what GStreamer does: limited range, BT.601 up to 576 rows, BT.709 above. The raw endpoint carries no
colorimetry; MJPEG is `1:4:0:0` (full-range BT.601) at every size.

The core owns these sockets (it clears stale ones at build), a consumer is the client: it mounts the
instance's `cam_<name>_sock` volume, runs with `ipc: host` (the shm plugin moves pixels through
`/dev/shm`; the socket only carries control), and reconnects when the core restarts.

A socket file does not mean the core is up: a killed core leaves one behind, and connecting to it is refused.
On the shm endpoints, do not test for the core by connecting and leaving at once: `shmsink` can take that for
an error, which ends the core. `plugins/ros2-bridge/wait_for_core.py` shows how to ask without connecting.

## Input (`camera.type: shm` — the core reads, another process writes)

The roles reverse: the **writer owns the socket**, the core is the client. Three framings, one
source:

| `shm.framing` | The writer sends | Stamps | Geometry / format |
|---|---|---|---|
| `raw` (default) | `video/x-raw` on a plain `shmsink` — any GStreamer pipeline | arrival (`system`), frame ids minted by the core — the USB/RTSP posture | PINNED in `shm:` (shm carries bytes, no caps) |
| `header` | `application/x-cam-frame` — the transport header + pixels | the header's timestamp, frame id and provenance | PINNED in `shm:` and CHECKED per frame |
| `unixfd` | native `video/x-raw` / `video/x-bayer` over `unixfdsink` (GStreamer ≥ 1.24 on BOTH sides: JP7) | `buffer.offset` = frame id, `offset_end` = capture ns (the core's own unixfd output convention) → `camera`; a writer that sets neither gets arrival stamps | self-describing caps, CHECKED against `shm:` per frame |

A ready-made writer for a **ROS 2 image topic** is the [ros2-source](../plugins/ros2-source) plugin:
`sensor_msgs/Image` or `CompressedImage` in, any of the three framings out, converted to the pinned
format. On JP6 hosts (GStreamer 1.20) the core has no `unixfdsrc`, so `unixfd` framing is refused at
open with the reason; `header` carries the same stamps there.

Rules the writer follows:

- Put the socket in the camera instance's `cam_<name>_sock` volume (`shm.socket_path`, default
  `/tmp/cam/in` — not one of the core's own endpoints) and run with `ipc: host`. Create the volume
  if it does not exist (`docker volume create cam_<name>_sock`); whichever side starts first may.
- Remove the file at that path before you bind it: a killed writer leaves its socket behind, `unixfdsink`
  refuses to start over it, and `shmsink` silently serves on `/tmp/cam/in.0` instead, where nobody looks.
- `shmsink wait-for-connection=false` (the core may not be up yet) and a `shm-size` that holds a few
  frames. `sync=true` when the frames come from a real clock, `false` for an as-fast-as-possible render.
- `unixfd`: the core ignores the PTS, so any will do. Another `unixfdsrc` reader of the same socket
  needs PTS on the writer pipeline's running time (above).
- Raw: exactly the pinned caps, or the core stops: a frame of the wrong size is a CONFIG mismatch
  (`SourceConfigChanged`), logged once with both sizes, and the process exits for a restart with the
  right `shm:` block — a reopen cannot fix it. Rows may be padded to 4 bytes, as GStreamer writes them,
  or not padded at all; both sizes are right. Header: geometry and pixel format are checked the same
  way; unparseable headers are dropped and counted (is the writer really sending
  `application/x-cam-frame`?). `ts_source` may be any value in `transport.TS_SOURCE_CODE`.

Rules the core follows:

- It waits for the socket: a missing socket is a cheap retry in the reconnect backoff loop, not a
  fault. A writer restart is a reconnect: the reader's bus ERROR or data starvation
  (`camera.reconnect_timeout_s`) flips the liveness watchdog and the reader pipeline is rebuilt.
  Minted frame ids keep counting across reconnects.
- Everything downstream is the live-camera path: the recorder (a lossless recording of the frames as
  delivered), the lifecycle, the plugin transport, the bridges, discovery (`source: shm`), replay.

A one-line writer for a bench or a smoke test:

```bash
gst-launch-1.0 videotestsrc is-live=true pattern=ball ! video/x-raw,format=RGB,width=640,height=480,framerate=10/1 \
  ! shmsink socket-path=/tmp/cam/in wait-for-connection=false shm-size=10000000 sync=true
```

run in a container with `--ipc=host -v cam_<name>_sock:/tmp/cam`, beside an instance whose config
says `camera: {type: shm}` and `shm: {pixel_format: RGB, width: 640, height: 480, frame_rate: 10}`
([`config/sensors/cam_shm.yaml`](../core-driver/config/sensors/cam_shm.yaml)).
