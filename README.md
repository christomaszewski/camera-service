# camera-service

A multi-source **camera service** on **GStreamer**, targeting **NVIDIA Jetson** (AGX Orin
on JetPack 6 or 7; portable to Jetson Thor). Capture sources are pluggable behind a small
`Source` interface, and three are implemented:
- **GigE Vision** (GVSP, via Aravis) — per-frame PTP/chunk timestamps; protocol-validated
  end-to-end against a patched chunk-emitting GVSP camera (the on-camera PTP experiment is
  the remaining hardware step);
- **USB/v4l2** — raw color/mono or encoded (MJPEG/H.264 stream-copied to disk verbatim),
  opt-in v4l2 SOF timestamps, hotplug reconnect; validated on the Orin with a real UVC camera;
- **RTSP** — self-configures codec/geometry from a live-stream probe, stream-copies the
  delivered bitstream, RTCP→NTP per-frame timestamps (gst ≥ 1.24; used once the camera's clock has
  passed a consistency check), login, reconnect with re-probe and resume on a keyframe; validated on
  the Orin against a real camera (H.265 4K, H.264 1080p).

One **input** source turns any other process on the host into a camera:
- **shm** — frames from another process's GStreamer `shmsink`: any pipeline's raw video (a
  simulator, a point-cloud preview, another instance's raw endpoint; caps pinned in config, arrival
  stamps) or the service's own header transport from a writer with real timestamps. The writer
  owns the socket; the core rides its restarts. See [docs/TRANSPORT.md](docs/TRANSPORT.md).

Two **playback** sources re-run the service against previously captured data (dev/repro/
roundtrip testing — recording, transport, and every plugin behave as if the camera were live):
- **replay** — a recorded run (`.mkv` parts + sidecar CSV/JSON): frames come back with their
  ORIGINAL per-frame stamps and provenance; lossless runs decode bit-exact, stream-copy runs
  re-deliver the original bitstream. See [`config/replay.yaml`](core-driver/config/replay.yaml).
- **pcap** — a Wireshark-on-Linux (usbmon) capture of a USB/UVC camera (e.g. a 16-bit thermal
  core's Y16, or MJPEG), reassembled back into frames with capture-time stamps. See
  [`config/pcap-thermal.yaml`](core-driver/config/pcap-thermal.yaml).

Whatever the source, the core attaches a **per-frame hardware timestamp** (PTP/chunk on GigE,
v4l2 SOF on USB, RTCP→NTP on RTSP — with a graceful provenance-tracked fallback ladder),
records a **lossless, temporally-compressed** video file, and fans the stream out to consumer
"plugins" (ROS2, ROS1, WebRTC, MQTT, ...).

> **Design & decisions** → [docs/DESIGN.md](docs/DESIGN.md) · **Status & roadmap** → [docs/ROADMAP.md](docs/ROADMAP.md) · **Lifecycle control (standby/active over Zenoh)** → [docs/LIFECYCLE.md](docs/LIFECYCLE.md) · **Health (ROS-diagnostics-shaped, over Zenoh)** → [docs/HEALTH.md](docs/HEALTH.md) · **PTP experiment** → [docs/ptp-timestamp-experiment.md](docs/ptp-timestamp-experiment.md) · **JetPack 7 (Orin) bring-up** → [docs/jetpack7-bringup.md](docs/jetpack7-bringup.md)

## Why it's built this way

- **The hardware timestamp is the pipeline's time base.** Each frame's PTP timestamp
  (parsed from chunk data) is mapped onto the GstBuffer PTS, so it propagates for free
  to the recording, the sidecar CSV, and every consumer (e.g. a ROS2 `header.stamp`).
  We don't time-stamp on arrival, so we don't bake in network/processing latency or jitter.
- **Producer / consumer split.** The **core** does the frame-loss-critical work — capture,
  timestamping, lossless recording — in one tightly-controlled pipeline. WebRTC, ROS2, and
  MQTT are best-effort **consumers** of a published transport, added without touching the core.
- **Pluggable capture sources, one shared pipeline.** A `Source` owns the frontend — device,
  per-frame timestamp policy, and a feeder — and hands every frame downstream as
  `(timestamp, frame_id, bytes)`. So GigE (Aravis), USB (v4l2), and RTSP share the *same*
  transport → recorder → ROS/WebRTC/discovery and the *same* timestamp-provenance handling;
  `camera.type` (default `gige`) picks the frontend. Encoded sources (USB MJPEG/H.264, RTSP)
  are dual-output: the recorder **stream-copies the delivered bitstream** (faithful, no
  re-encode) while a parallel decode branch feeds live consumers raw frames.
- **The GigE source is a small appsrc feeder, not a custom GStreamer plugin.** The stock `aravissrc`
  element hides `frame_id` and chunk data and recycles the camera buffer internally, so it
  can't give us a per-frame PTP timestamp keyed by frame id. Instead a ~30-line Python loop
  pops Aravis buffers, reads `frame_id` + `ChunkTimestamp`, stamps the PTS, and pushes into a
  standard `appsrc`. Everything after that (`tee → mkv / shm / webrtc`) is ordinary GStreamer.

## Pipeline

```
Aravis stream  ──►  [feeder: read frame_id + PTP ChunkTimestamp;        ──► appsrc ──► tee ──┬─► recorder (lossless, temporal) ─► splitmuxsink .mkv
 (GigE cam,           set PTS = ts − base; write CSV row]                                     ├─► plugin transport (JP7: unixfd · JP6: shm+header) ─► plugins (ROS2, ...)
  PTP slave)                                                                                  └─► webrtcsink (lossy, low-latency) ─► remote viewers
```

The recorder is **pluggable / capability-detecting**:

| Capture format | Encoder | Lossless | Temporal | HW |
|---|---|---|---|---|
| Mono8 / Bayer*8 | `hw-hevc-lossless` (NVENC, NV24) | ✅ bit-exact | ✅ | ✅ |
| Mono16 / Bayer*16 | `ffv1` | ✅ | ❌ intra-only | ❌ |
| 8-bit + temporal, no NVENC | `x265-lossless` (set explicitly) | ✅ | ✅ | ❌ CPU |
| 8-bit, lower CPU / configurable quality | `x264` (set explicitly) | ❌ lossy | ✅ | ❌ CPU |

Bit-exact on the NVENC and x265 paths depends on the full-range pin added after v1.12.0: older
recordings taller than 576 rows are a few codes off the sensor. See
[8-bit lossless and the colour step](docs/recording-tuning.md#8-bit-lossless-and-the-colour-step).

`auto` remains lossless/source-copy. See [H.264 recording settings](docs/recording-tuning.md#optional-h264-recording)
for `x264_crf` quality and `x264_preset` speed controls.

> On Orin, hardware lossless is **8-bit only** — there is no 10/12-bit HW lossless and no AV1
> lossless. Choose 8-bit capture for the full hardware path, or FFV1 for higher bit depth.
> `x265-lossless` is 8-bit-only too: >8-bit capture rides in a GRAY16 container that x265's
> ≤12-bit input formats can't carry, so the recorder falls back to FFV1 (with a warning) rather
> than silently dropping sensor bits. Encoder elements are also **probed at build time**: if the
> selected encoder is missing on the host (e.g. no NVENC on an x86 dev box or in a container
> without the L4T stack), the recorder warns and records FFV1 instead of failing the pipeline.
> The **FFV1 path is multi-threaded** (`slices`): single-threaded FFV1 caps ~27 fps for 16-bit
> 640×512 on an Orin core, so a 60 fps 16-bit (thermal) camera needs the slice parallelism to keep
> up — once it does, sustained disk write (~25–30 MB/s for 16-bit) is the next ceiling to watch.

### 16-bit / thermal (radiometric) cameras
A 16-bit mono camera (Y16 → `GRAY16_LE`) records **FFV1 lossless with all 16 bits intact** and
publishes the raw counts as a `mono16` ROS topic — both kept radiometric for analysis. For the
WebRTC **operator preview**, set `CAM_WEBRTC_NORMALIZE: auto` on the webrtc-bridge: it
percentile-stretches GRAY16→GRAY8 so the picture is visible (a plain 16→8 convert keeps only the
top byte, which renders LSB-aligned thermal data near-black). The stretch is preview-only — the
recording and ROS topic are untouched. See [`cam_thermal.yaml`](core-driver/config/sensors/cam_thermal.yaml)
and the [webrtc-bridge README](plugins/webrtc-bridge/README.md).

## Repo layout

```
core-driver/            # the producer service
  cam_driver/          # config, pipeline, recorder, sidecar, transport
    sources/            # the capture-source seam: base (Source), gstbase, gige (Aravis), usb (v4l2), rtsp, factory
  main.py               # entry point
  config/camera.yaml    # camera + recording + preview settings
  Dockerfile
tools/jp6-modern/       # EXPERIMENT (docs/jp6-modern-userspace.md): a 26.04 userspace on a JP6 host -- probe + wrapper
                        #   (docs/hardware-test-procedure.md: the full on-hardware test day, baseline + experiment)
plugins/                # consumer apps: ros2-bridge, ros1-bridge, webrtc-bridge (mqtt-telemetry, ... as examples);
                        #   ros2-source is the reverse: a ROS 2 image topic feeding a shm-input instance
docker-compose.yml
```

## Outputs

For a recording named `cam`, each RUN gets a UTC-stamped prefix `cam-<YYYYmmdd-HHMMSS>` (so a
restart — e.g. compose restarting a crashed core — starts a new run beside the old one instead
of overwriting it) and the core writes:
- `cam-<stamp>-00000.mkv`, `cam-<stamp>-00001.mkv`, ... — bounded, lossless video segments (Matroska).
- `cam-<stamp>.csv` — one row per frame: `frame_id, pts_ns, timestamp_ns, source, chunk_ns, camera_ns, system_ns`
  (the three candidate timestamps are logged side-by-side — see the PTP experiment below).
- `cam-<stamp>.json` — header: absolute `base_timestamp_ns`, time-base source, pixel format,
  Bayer pattern, bit depth, geometry, tick frequency, and the PTS↔absolute-time convention.

`absolute_ns = pts_ns + base_timestamp_ns` (epoch defined by `timestamp_source`; PTP time when locked).

## Run (on the Jetson)

Host prep (once):
```bash
sudo ip link set <cam-iface> mtu 9000          # jumbo frames for GigE Vision
sudo sysctl -w net.core.rmem_max=33554432      # larger socket receive buffers
# PTP grandmaster (so the camera can slave its clock):
#   sudo ptp4l -i <cam-iface> -m   &&   sudo phc2sys -a -r
```

Build & run — one **sensor config** drives one camera's stack via `cam-up`. Start from the
closest real-camera template under [core-driver/config/sensors/](core-driver/config/sensors/)
(each is heavily commented with the host prep + knobs for that camera class):

| Camera | Template | Notes |
|---|---|---|
| **any** (config reference) | `camera.example.yaml` | the FULL config surface in one nameless file — every knob present, alternatives commented. This is also what `rig pkg add public/camera-service` seeds a new instance with (declared `examples:` in [rigging.yaml](rigging.yaml)) |
| GigE Vision (PTP/chunk, mono or Bayer) | `cam_gige.yaml` | host MTU 9000 + `ptp4l`/`phc2sys`; the [PTP experiment](docs/ptp-timestamp-experiment.md) config |
| RTSP (H.264/H.265, up to 4K) | `cam_rtsp.yaml` | self-probes codec/geometry; stream-copy record; `rtsp.timestamps` / `rtsp.decoder` for cameras with a wrong frame clock or no keyframes |
| USB / UVC (MJPEG or raw) | `cam_usb.yaml` | map the v4l2 device in; MJPEG stream-copies to disk |
| 16-bit radiometric **thermal** (Y16) | `cam_thermal.yaml` | FFV1 16-bit record + `mono16` ROS; `CAM_WEBRTC_NORMALIZE` gives a visible preview |
| fake / dev (no hardware) | `cam_a.yaml`, `cam_b.yaml` | in-process Aravis fake camera |

```bash
mkdir -p recordings
cp core-driver/config/sensors/cam_gige.yaml core-driver/config/sensors/my-cam.yaml   # pick the closest, then edit it
./cam-up config/sensors/my-cam.yaml             # brings up core + the plugins the config enables
```

## Testing without a camera

No GigE Vision hardware needed — Aravis ships a fake camera.

```bash
# In-process fake (Mono8 512x512 @ 25 fps, no network). Exercises the full
# capture -> timestamp -> recorder -> CSV chain end-to-end on the Orin:
docker compose run --rm core-driver main.py -c config/fake-camera.yaml
```

The fake camera has **no chunk/PTP support**, so the timestamp source logs a graceful
fall back to `camera` (host realtime) — that's expected. `config/fake-camera.yaml` records
with `encoder: auto`: on a Jetson that validates the NVENC path; on a host without NVENC
(the dev container, an x86 box) the recorder warns and falls back to FFV1, exercising the
encoder-availability probe end-to-end.

The chunk-PTP parsing the fake camera *can't* drive is covered by a hardware-free unit test:

```bash
python3 core-driver/tests/test_timestamps.py     # or: pytest core-driver/tests
```

(A networked fake — real GVSP with chunk data, for discovery/packet-path testing — is the
patched-Aravis emitter in [`tools/gvsp-chunk-emitter/`](tools/gvsp-chunk-emitter).)

### Playback sources (replay a recording or a pcap)

Previously captured data can drive the whole service — no camera, but *real* frames:

```bash
# Replay a recorded run (mkv parts + sidecar): original stamps/provenance, optional
# re-record (lossless runs roundtrip bit-exact -- that's what replay_test.sh asserts):
docker run --rm -v "$PWD/core-driver:/app" -v /path/to/run:/replay cam-dev \
  python3 main.py -c config/replay.yaml

# Replay a Wireshark/usbmon capture of a USB (UVC) camera -- e.g. a Y16 thermal core:
docker run --rm -v "$PWD/core-driver:/app" -v /path/to/captures:/input cam-dev \
  python3 main.py -c config/pcap-thermal.yaml
```

**Through `cam-up`** the input mount is derived from the config -- no `-v` to remember. A
playback source (`camera.type: pcap` or `replay`) makes cam-up apply
[`docker-compose.input.yml`](docker-compose.input.yml), which binds the data in **read-only**.
The path in the YAML picks the shape:

```yaml
pcap:
  path: /data/captures/thermal.pcapng   # ABSOLUTE -> bound to ITSELF (host path == container
  #                                       path), so one path is true on both sides and `rig bake`
  #                                       leaves it literal. Same self-mapping as the usb overlay.
  path: thermal.pcapng                  # BARE NAME -> resolved under the deployment's input
  #                                       FOLDER, so the config travels between boxes unchanged.
```

For a bare name the folder comes from **`CAM_INPUT_DIR`** (an absolute host path is self-mapped;
unset falls back to `./input` -> `/input`, the mount point above):

```bash
CAM_INPUT_DIR=/data/captures ./cam-up config/sensors/cam_thermal_pcap.yaml up
```

A `replay.path` already inside the data root (`/data/recordings`, or `$RIG_DATA_DIR`) needs no
extra mount -- the base compose already binds that root read-write, so cam-up leaves it alone
rather than shadowing it with a read-only bind.

Both pace to the data's own timestamps (`speed`, `loop`, `retime: wall` knobs) and fail
legibly — the pcap parser can even tell you the camera's real format/geometry when the config
mismatches, if the capture includes the device enumeration. A `replay` plays **every session**
a run directory holds for the instance (one per lifecycle activate), in timeline order with
the recorded gaps between them; `replay.run` pins one, and `replay.sessions` selects
an exact list (mutually exclusive with `run`). At end-of-data the recording
finalizes and the process either **holds** (keys served, `restart` accepted — the default
whenever the control plane is on, so a run rig brought up does not exit-and-restart under
compose) or exits 0 (`playback.on_finish: exit`, the bare-tool shape; `loop: true` makes a
long-lived fake camera for plugin development either way). The `playback:` block also
places a replay on a *shared* timeline — `initial_state: paused` + `start_at_unix_s` (a
release gate every producer of a replay gets), `epoch_unix_ns` (the zero the bag player
counts from), `from_s`/`to_s` (a window) — see [docs/PLAYBACK.md](docs/PLAYBACK.md)

For lower decode cost, `rig run export RUN --service camera-service` generates this
service's default H.264 proxies under the original run. Replay selects them only
with `--use-proxies`; original recordings stay untouched. The profile also converts
16-bit mono recordings using WebRTC's auto contrast normalization. Those proxies
replay as 8-bit visual intensities, so use originals when consumers need radiometric
counts or 16-bit data. See
[offline proxy exports](docs/proxy-exports.md) for formats, reuse, native image
requirements, exact session bindings and provenance.
"Timeline". A playback source feeds the recording through *blocking* appsrcs, so `speed: 0`
(as fast as the pipeline drains) is lossless: the reader waits for the encoder instead of
dropping. One caveat: a run containing a recorded gap longer than 60 s replays with that gap
collapsed in the re-recorded `pts_ns` (the PTS guard treats a larger forward step as a
clock-source change; the sidecar keeps the true stamps).

### Dev container (run the producer without a Jetson)

[core-driver/Dockerfile.dev](core-driver/Dockerfile.dev) defaults to Ubuntu 26.04 with pinned
GStreamer 1.28.10 and Aravis, with no NVIDIA stack. The dev platform uses `cam-dev:dev`,
`webrtc-bridge:dev` and `ros2-bridge:dev`, with unixfd transport selected for both bridges.
It runs fake/live software capture, timestamps, CSV/JSON and FFV1 recording on ARM64 or x86.
NVENC and physical PTP/chunk timestamps still need Jetson/sensor hardware.

```bash
# Build the core and the plugins enabled in this sensor config:
./cam-up --dev config/sensors/cam_b.yaml build
CAM_DEV_IMAGE=cam-dev:dev ./core-driver/tools/dev_test.sh
```

`CAM_PLATFORM=dev`, `RIG_TARGET_PLATFORM=dev` and `RIG_IMAGE_TAG=dev` select the same defaults.
No per-image or transport overrides are required. Dev defaults to host networking so camera
replay shares the host ROS/Zenoh graph and WebRTC media can reach viewers. Set `CAM_NETWORK=bridge`
explicitly to use bridge networking; configure reachable router endpoints and WebRTC media routing
for that mode. See [PLAYBACK.md](docs/PLAYBACK.md#pinned-gstreamer-12810-on-a-development-machine)
for builds and compatibility options.

For iteration, mount the code live so edits need no rebuild:
`docker run --rm -v "$PWD/core-driver:/app" cam-dev:dev <cmd>`. The
[shm_probe](core-driver/tools/shm_probe.py) tool reads either unixfd or headered shm.

## Post-processing (verify lossless + recover original frames)

```bash
# Decode back to raw frames
ffmpeg -i cam-<stamp>-00000.mkv -vf extractplanes=y -pix_fmt gray8 -f rawvideo frames.raw   # 8-bit HEVC: Y plane = mosaic
ffmpeg -i cam-<stamp>-00000.mkv -f rawvideo -pix_fmt gray8 frames.raw      # 8-bit FFV1
ffmpeg -i cam-<stamp>-00000.mkv -f rawvideo -pix_fmt gray16le frames.raw   # 16-bit (Mono16 / thermal Y16)
# Confirm bit-exact round trip
ffmpeg -i cam-<stamp>-00000.mkv -i source.y4m -lavfi psnr -f null -        # expect psnr_avg:inf
```
Use `extractplanes` for HEVC: a plain `-pix_fmt gray8` rescales Y unless the bitstream signals full
range, and the recording's range lives in the sidecar (`recording_colorimetry`), not the stream.
For raw Bayer recorded as gray, debayer using `bayer_pattern` from the JSON header after extraction.
The JSON header records `bits_per_pixel`, so pick `gray8` vs `gray16le` from it.

Two header fields say the track holds the frame in a rearranged form, and replay and export undo both
for you: `cfa_tile_mode` (8-bit Bayer, `cam_driver.bayer_tile.untile_cfa`) and `gray16_split_mode`
(16-bit stored through the 8-bit encoder). By hand, a `fold` recording is the 8-bit HEVC line above —
which yields frames of `2 × width` by `height` — followed by:

```python
from cam_driver import gray16_split      # stored: high bytes | low bytes, side by side
frame16 = gray16_split.join(stored_frame, width, height, big_endian=(pixel_format == "GRAY16_BE"))
```

## Transport endpoints (for plugins)

The core publishes frames to same-host consumers on a per-sensor **`plugin_endpoint`**, whose
implementation is picked at build time by capability ([pipeline.py](core-driver/cam_driver/pipeline.py);
see [docs/unixfd-migration.md](docs/unixfd-migration.md)):

- **JP7 (GStreamer ≥ 1.24): `unixfd`** (default `/tmp/cam/unixfd`) — native caps (`video/x-raw`
  GRAY8/16, or `video/x-bayer` for 8-bit CFA) with PTS intact; `frame_id` rides in the buffer
  `offset` and the absolute PTP capture time (ns) in `offset_end`. Self-describing, no header —
  this **replaces** the shm+header endpoint where `unixfdsink` exists.
- **JP6 (GStreamer 1.20): shm + header** (`application/x-cam-frame`, default `/tmp/cam/frames`) —
  shm carries only bytes (PTS/metadata are dropped), so each frame is prefixed with a 36-byte
  FrameHeader ([transport.py](core-driver/cam_driver/transport.py)) carrying absolute PTP
  `timestamp_ns` + `frame_id` + geometry + provenance.
- **`raw_endpoint`** (`video/x-raw`, default off, `/tmp/cam/raw`) — a standard, header-free shm
  stream for generic same-host tools on either platform (no precise timestamps — an inherent shm
  limitation; that's what the egress layer, WebRTC/Zenoh, is for).

The C++ ros2-bridge ships a consumer for each (`CamUnixfdBridge` / `CamHeaderBridge`, selected by
`CAM_PLATFORM`) and stamps its messages from the carried capture time either way. Optional
`max_rate_hz` caps the plugin-endpoint publish rate — as every-Nth-frame decimation
(`N = ceil(source fps / cap)`, so the cap is never exceeded and frames are evenly spaced; a cap that
divides the source rate lands exactly on it, `24 fps` at `10` gives every 3rd frame = 8 Hz). Both endpoints are configured under
`transport:` in the camera config. The `plugins:` list is consumed by the per-sensor supervisor
([supervisor.py](core-driver/supervisor.py)) — the core container's entrypoint — which spawns each
enabled `isolation: process` plugin; `isolation: container` plugins run as compose siblings.

## Per-sensor deployment

One sensor = one config under [core-driver/config/sensors/](core-driver/config/sensors/) — the single
source of truth. **[`cam-up`](cam-up)** reads it, turns the enabled `isolation: container` plugins into
Docker Compose **profiles**, and brings up that sensor's stack:

```bash
./cam-up config/sensors/cam_a.yaml          # Jetson: auto-detects JP6 (l4t/nvidia) or JP7 (runc/CDI), host net
./cam-up --jp6m config/sensors/cam_a.yaml   # JP6 host on the 26.04 userspace (GStreamer 1.28, unixfd; docs/jp6-modern-userspace.md)
./cam-up --dev config/sensors/cam_a.yaml    # no Jetson (laptop/CI): cam-dev core, no NVIDIA
./cam-up config/sensors/cam_a.yaml down     # tear it down
```

- **JP6/JP7 is auto-detected per host** (`/etc/nv_tegra_release`): a JetPack 7 Orin gets the runc + CDI
  NVENC overlay automatically, JetPack 6 the l4t base + nvidia runtime. Override with `--jp6`/`--jp7` or
  `CAM_PLATFORM`. It's a host fact, so `rig` pins it per host, never per sensor.
- **Each heavy plugin is its own compose fragment** (`plugins/<x>/compose.yml`), pulled into
  [docker-compose.yml](docker-compose.yml) via `include:` and run only when its profile is on. Adding a
  plugin to a sensor = flipping `enabled: true` in the config, not editing compose. (Needs Compose ≥ 2.20.)
- **Two plugin homes:** lightweight plugins (`isolation: process`) run in-image, spawned by the
  **supervisor** ([supervisor.py](core-driver/supervisor.py)) — the core container's entrypoint, which also
  forwards shutdown so the core finalizes its recording. Heavy ones (`isolation: container` — ros2-bridge,
  webrtc-bridge) are compose siblings.
- **Multiple cameras** = the same files run as multiple projects. `cam-up cam_a` and `cam-up cam_b`
  coexist — each its own compose project, shm volume, ROS namespace, and WebRTC port, all derived from the
  per-sensor config (host networking is shared, so ports/topics are namespaced per camera).
- **shm is a host-level interface, not stack-scoped:** the transport is a stable external volume
  (`cam_<name>_sock`) + `ipc: host`, so *other* sensor or autonomy stacks read a sensor's frames by
  mounting that volume + `--ipc=host`.
- **Drops into a vehicle-level orchestrator** (e.g. `rig`) without coupling this repo to it. `cam-up`
  accepts a config from **any host path** (a vehicle-wide inventory, not only `core-driver/config/sensors/`
  — it auto-mounts an out-of-repo config into the container); exposes `up -d` / `down` / `ps` / `logs` on
  one config; passes `ROS_DOMAIN_ID` / `RMW_IMPLEMENTATION` through so every stack shares one ROS 2 graph
  (default `rmw_zenoh_cpp`, via a shared per-host `rmw_zenohd` router — `--zenohd` / `tools/zenohd.sh`);
  and ships a [`rigging.yaml`](rigging.yaml) descriptor telling the orchestrator how to invoke it. The
  dependency is one-way — this repo stays fully standalone. (`service:` + `name:` are the routing keys;
  the core exposes a health check so `rig status` is real.) See [DESIGN.md](docs/DESIGN.md).

```bash
./tools/orchestration_test.sh            # validate the whole model without a Jetson or camera
./core-driver/tools/supervisor_test.sh   # validate the in-image supervisor path
```

### Standby / active (lifecycle control)

The camera streams to consumers in **either** state; a transition switches the lossless **recorder**,
which runs as a *session* with its own run prefix + sidecar (`<prefix>-00000.mkv` + `.csv/.json`),
finalized on every deactivate — any number of times per process. `control.initial_state` picks the
boot state (`active`, the default: record from the first frame; `inactive`: standby until told); a
**crash restart resumes the last commanded state**, a clean stop forgets it. Local control needs
nothing but signals (the supervisor forwards them to the core):

```bash
docker kill -s USR1 <core container>     # activate: open a recording session
docker kill -s USR2 <core container>     # deactivate: finalize it (files closed within ~5 s)
```

Sessions are named `<prefix>-<UTCstamp>` (an orchestrator's `run_id` is folded in), a stream-copy
H.264/H.265 session waits for the next keyframe before muxing (attested as
`session.skipped_awaiting_keyframe` in the JSON), and the JSON sidecar carries the session's own
counters (`session.*`) beside the drop summary — which is the session's *delta* of the process
counters. See [DESIGN.md](docs/DESIGN.md) ("Lifecycle") and `control:` in
[camera.example.yaml](core-driver/config/sensors/camera.example.yaml).

**Over Zenoh** ([docs/LIFECYCLE.md](docs/LIFECYCLE.md) — the contract the dashboard / orchestrator
binds to; any rig service can implement the same keys): presence (a liveliness token) + the state
descriptor at `fleet/<VEHICLE_ID>/svc/<name>/lifecycle`, transitions via a `get` on
`…/lifecycle/change_state` with `{"transition": "activate"}` (the reply comes when the files are
closed), and every transition published on `…/lifecycle/state`. The core's session is a **peer**:
it connects to the vehicle's `rmw_zenohd` when there is one (`ZENOH_CONNECT`, default
`tcp/localhost:7447`) and scouts a stock `zenohd` otherwise — it also runs with **no router at all**,
and a router that comes up later gets linked within seconds. Best-effort by construction: no binding
or no router means signals only, never a stopped camera.

```bash
# from any host with the python binding, e.g. the dev container: `python3 -c ...` or the probe
python3 core-driver/tools/lifecycle_probe.py --connect tcp/<vehicle>:7447 --steps wait-put get activate wait-state:active
```

### Health

Every core publishes a health snapshot shaped like ROS 2 `diagnostic_msgs/DiagnosticArray`
([docs/HEALTH.md](docs/HEALTH.md)) on the same zenoh session: `fleet/<VEHICLE_ID>/svc/<name>/health`
(token + queryable = the latest snapshot) and `…/health/state` (every second). It carries `stream`
(fps, frame age, drops, reconnecting) and `recording` (state, errors, free disk) for every source,
plus `camera` for a GigE camera (temperatures, uptime, supply, link speed, PTP state — whatever
GenICam features the camera has) or a FLIR Boson (FPA temperature, FFC state — over its serial
command channel, `usb.control_protocol: flir-boson` + `usb.control_device`). Levels are ROS's OK/WARN/ERROR/STALE; thresholds are
`health.limits` in the sensor YAML. The same snapshot is written to `/tmp/cam/health.json` on the
socket volume, and each recording session's JSON gets a `health` summary (worst level, min/max per
value) of the conditions it was recorded in.

### Playback control (pcap / replay sources)

A source that plays a recording back is controllable at runtime over the **same** zenoh session
([docs/PLAYBACK.md](docs/PLAYBACK.md)): presence + descriptor at `fleet/<VEHICLE_ID>/svc/<name>/playback`
(state `playing | paused | finished`, `speed`, `loop`, `cycle`, `position_s`), requests via a `get` on
`…/playback/control` with `{"op": "pause" | "resume" | "set_speed" | "set_loop" | "restart", …}`, and
every change (plus ~1 Hz position while playing) on `…/playback/state`. A finished replay holds and
accepts `restart`; the descriptor also says which session of the run is playing (`source_path`,
`session`/`sessions`) and the timeline zero (`epoch_unix_ns`). **A live camera never
declares these keys** — the capability is advertised, not inferred from `source:` in the media
descriptor — so a viewer offers playback controls exactly where there is playback to control.
Recording is independent: pausing playback while a session is active simply records nothing (no gap
is written, because nothing was played); `speed` changes how fast frames reach the recorder, not the
file; `restart` records the data again from its start into the same session.

## Status & roadmap

- [x] **P0** project scaffold + container
- [x] **P1** timestamp spine — custom Aravis appsrc, PTP via `GevIEEE1588`, chunk `Timestamp`/`FrameID`, fallback ladder, sidecar CSV + JSON
- [x] **P2** pluggable lossless recorder (HW HEVC-lossless / FFV1 / x265) — software FFV1 validated in
  containers; **NVENC HW lossless validated bit-exact on a JP7.2 Orin AGX at 512×512** (60/60
  random-noise frames, worst |Δ| = 0, 1.32× raw — see [docs/jetpack7-bringup.md](docs/jetpack7-bringup.md)).
  Above 576 rows it needs the full-range pin, validated at 2448×2048 on an R39 Orin; **JP6 is not yet validated**
- [x] **P3** transport + consumers — shm publish (header endpoint + optional raw `video/x-raw`), the C++
  `rclcpp` **ros2-bridge** ([plugins/ros2-bridge](plugins/ros2-bridge); raw + lazy compressed `Image` with the
  capture time in `header.stamp`), and the config-driven **per-sensor supervisor**
  ([supervisor.py](core-driver/supervisor.py)). All validated end-to-end in containers.
- [x] **P4** WebRTC consumer — gst-plugins-rs `webrtcsink` (lossy low-latency, encodes internally,
  congestion-controlled, multi-viewer) as a sibling container on the plugin endpoint (unixfd on JP7,
  shm+header on JP6 — capture timestamps survive for the in-bridge latency metrics/overlay)
  ([plugins/webrtc-bridge](plugins/webrtc-bridge)). Headless `webrtcsink → webrtcsrc` loopback validated in
  containers **and end-to-end on an R39 Orin AGX with HW NVENC** (webrtcsink selects `nvv4l2h264enc`; note
  webrtcsink pins H.264 **constrained-baseline** through gst-plugins-rs 0.15 — see the
  [bridge README](plugins/webrtc-bridge/README.md)). Browser viewing still to try.
- [ ] **P5** hardening *(in progress)* — **source reconnect/backoff** ✅ (GigE `control-lost` + data-starvation
  watchdogs, USB hotplug, RTSP re-probe-on-reopen; pipeline stays up, monotonic-PTS guard);
  **JetPack 7 bring-up** ✅ (JP7.2 Orin: CDI injection, `unixfd` transport shipped —
  [docs/jetpack7-bringup.md](docs/jetpack7-bringup.md)); disk-full + NVENC session budget next, then
  Thor portability (`nvunixfd` zero-copy, sm_110 is Thor-only).
- [x] **P6** lifecycle control plane — **standby/active with a per-session recorder** (`inactive` boots
  streaming-only; SIGUSR1/SIGUSR2 open and finalize recording sessions; a crash restart resumes the last
  commanded state) and the **zenoh control plane** ([docs/LIFECYCLE.md](docs/LIFECYCLE.md):
  `fleet/<vehicle>/svc/<instance>/lifecycle…`, peer mode, no router required). Validated in containers —
  [`lifecycle_test.sh`](core-driver/tools/lifecycle_test.sh) incl. router-less zenoh round-trips; the
  `rmw_zenohd` + dashboard path is the remaining on-vehicle check.

### Testing tools (no Jetson, no camera)
The data path is validated by actually running it in containers — including the **real Aravis
chunk-parse path** via a patched chunk-emitting GV camera:
- [core-driver/tools/dev_test.sh](core-driver/tools/dev_test.sh) — producer: capture → timestamp → encoder-fallback probe → FFV1 → shm
- [docs/TESTING.md](docs/TESTING.md) — CI matrix, branch coverage reports, live recording failures,
  concurrent settings changes, damaged archives, and repeated-session resource checks; run the
  same hardware-free Python gate with `bash tools/ci_test.sh`.
- [core-driver/tools/lifecycle_test.sh](core-driver/tools/lifecycle_test.sh) — **standby/active lifecycle**: boot `inactive` (consumers fed, nothing recorded) → SIGUSR1/SIGUSR2 recording sessions as finalized runs (threshold-split segments, CSV rows, self-attesting JSON) → KILL + restart resumes `active`; then the **zenoh control plane with no router** (presence, descriptor, `change_state` round-trips, state publications, DELETE on stop — the probe stands in for a router)
- [core-driver/tools/usb_test.sh](core-driver/tools/usb_test.sh) — USB source: raw, **MJPEG stream-copy** (dual-output), color/FFV1, and a mid-stream **H.264 session gated to its first keyframe**
- [core-driver/tools/rtsp_test.sh](core-driver/tools/rtsp_test.sh) — RTSP source: local fake server → stream-copy record + **RTCP→NTP provenance** (CSV-checked)
- [core-driver/tools/rtsp_reconnect_test.sh](core-driver/tools/rtsp_reconnect_test.sh) — RTSP stall/recovery: kill + restart the server, assert detect → reopen → frames resume
- [core-driver/tests/test_replay_source.py](core-driver/tests/test_replay_source.py) — **the replay source over a fabricated run** (dev container: real FFV1 parts + sidecars, the real reader, a fake consumer): sessions in timeline order with the gap capped / verbatim under an epoch, the window, the paused boot's one preview frame, restart from the end, shape refusal, provenance
- [core-driver/tools/replay_test.sh](core-driver/tools/replay_test.sh) — **replay source roundtrips**: record (GRAY8/GRAY16 FFV1, MJPEG stream-copy) → replay → re-record; sidecar CSV **identical**, frames/bitstream **bit-identical**
- [core-driver/tools/pcap_test.sh](core-driver/tools/pcap_test.sh) — **pcap source**: synthetic usbmon capture (known Y16 ramps + noise/ERR/truncated URBs) → full service → recording **bit-exact** with the capture's timestamps
- [plugins/ros2-bridge/tools/bridge_test.sh](plugins/ros2-bridge/tools/bridge_test.sh) — full chain → ROS2 raw + compressed `Image`
- [core-driver/tools/supervisor_test.sh](core-driver/tools/supervisor_test.sh) — supervisor spawn / manage / clean teardown
- [tools/gvsp-chunk-emitter/gvsp_test.sh](tools/gvsp-chunk-emitter) — **real GVSP + chunk-timestamp extraction** (patched Aravis fake camera)
- [tools/gvsp-chunk-emitter/roundtrip_test.sh](tools/gvsp-chunk-emitter) — **full input→output round-trip**: known frames+timestamps → GVSP → recording, compared **bit-exact against the exact transmitted bytes** (lossless + timestamp fidelity). Defaults to random noise; pass a video file (`roundtrip_test.sh clip.mkv`) to round-trip real footage instead.
- [plugins/webrtc-bridge/tools/webrtc_test.sh](plugins/webrtc-bridge/tools/webrtc_test.sh) — **WebRTC egress**: headered shm / raw shm / unixfd → `webrtcsink` → `webrtcsrc` decode (headless, no browser; asserts the capture→encode latency heartbeat), plus the viewer-session behaviours: idle gate, shared encoder, a silent viewer being ended
- [tools/orchestration_test.sh](tools/orchestration_test.sh) — **config-driven multi-sensor deploy**: `cam-up` profile selection, two cameras side by side (isolated projects), cross-stack shm read
- [tools/gvsp-chunk-emitter/reconnect_test.sh](tools/gvsp-chunk-emitter) — **camera reconnect/backoff**: kill the GVSP emitter mid-stream, restart it; the core detects, backs off, reconnects, resumes, and finalizes a valid recording

### Still needs a real GigE camera
(The NVENC recorder, the RTSP source, and the USB source are Orin-validated — see
[docs/jetpack7-bringup.md](docs/jetpack7-bringup.md) and the `core-driver/tools/orin_*.sh` scripts.)
- **Camera-specific PTP/chunk behaviour** — the exact chunk node names (`arv-tool-0.8 features`) and which of
  `chunk_ns`/`camera_ns`/`system_ns` is the authoritative PTP capture time (the [PTP experiment](docs/ptp-timestamp-experiment.md));
- **packed pixel formats** (Mono10p/Mono12Packed) need an unpack step not yet implemented.

## License

[Apache-2.0](LICENSE).

## Portable builds and reconstructed replay

The dev runtime uses code baked into the image. For live source editing from a full checkout, use
`./cam-up --dev --source CONFIG up -d`; `--source` is refused when `core-driver/supervisor.py` is absent.
This keeps a vendored/reconstructed launch surface from hiding `/app` and breaking supervisor startup.
The `dev` image supports Linux arm64 and amd64. Rig builds both CPU members and every declared Jetson
runtime by default; see [the build contract](docs/fleet-build-contract.md).
