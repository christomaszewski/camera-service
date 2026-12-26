# Design & decision log

The *why* behind the code — architecture, the decisions we made and the reasoning, and the
platform constraints that shaped them. Read this with [README.md](../README.md) (how to run) and
[ROADMAP.md](ROADMAP.md) (status / what's next). If you're a future session picking this up: this
file plus ROADMAP.md should get you oriented without re-deriving anything.

## Goal & context

A **multi-source camera service** on **GStreamer**, deployed on **NVIDIA Jetson** (AGX Orin on
JetPack 6 or 7; also Thor). Capture sources are pluggable behind a `Source` interface, and three
are implemented: **GigE Vision (GVSP, via Aravis)** with PTP/chunk timestamps (protocol-validated
against a chunk-emitting GVSP fake; real-camera PTP is the remaining hardware step), **USB/v4l2**
(raw or MJPEG/H.264 stream-copy, hotplug reconnect — Orin-validated), and **RTSP** (probe-on-open
self-configuration, stream-copy, RTCP→NTP timestamps once the camera's clock has proved consistent —
Orin-validated against a real camera, H.265 4K and H.264 1080p). It must: extract **per-frame hardware timestamps** (PTP/chunk on GigE, v4l2 SOF on USB,
RTCP→NTP on RTSP) so we record true sensor-capture time (not arrival time, which carries network +
processing latency/jitter); record **losslessly with temporal compression** (stream-copying
already-encoded delivery verbatim); and **distribute** frames to consumer "plugins" (ROS2, WebRTC, MQTT, …).
Dev happens on macOS; everything actually runs on the Jetson in Docker (and in CI-style container
tests — see ROADMAP).

## Architecture spine (three unifying ideas)

1. **The hardware timestamp is the pipeline's time base.** Each frame's PTP/chunk timestamp is
   mapped onto the GstBuffer PTS (offset to a per-recording base; the absolute base is stored in the
   sidecar). It then propagates for free to the recording, the sidecar CSV, and every consumer (e.g.
   a ROS2 `header.stamp`). We never timestamp on arrival.
2. **Producer / consumer split.** The **core** does the frame-loss-critical work — capture,
   timestamping, lossless recording — in one tightly-controlled pipeline. WebRTC, ROS2, MQTT are
   best-effort **consumers** of a published transport, added without touching the core. WebRTC is
   "just another consumer," not an in-core tee.
3. **Pluggable capture sources behind one pipeline.** A `Source` owns the frontend (device,
   per-frame timestamp policy, feeder) and delivers each frame to the shared pipeline as
   `(FrameStamp, image_bytes)` via one callback — so everything downstream (appsrc → tee → recorder /
   transport / preview / discovery) is source-agnostic and every source shares the *same*
   timestamp-provenance, recording, and distribution path. Three sources sit behind the seam:
   **gige** (the Aravis feeder), and the `GstPipelineSource`-based **usb** (`v4l2src`) and **rtsp**
   (`rtspsrc`) — both of which are *dual-output* for encoded delivery: the recorder stream-copies the
   delivered MJPEG/H.264/H.265 verbatim while a parallel decode branch feeds raw frames to consumers.
   `camera.type` (default `gige`) selects the frontend.

   An RTSP frame starts out with its arrival time. `sources/rtpclock.py` compares the camera's frame
   timestamps with its own RTCP sender reports; when two reports agree (~10 s) and the camera's clock is
   within 1 s of the host's, the stamps move over to the camera's time gradually, so a recording never
   steps. A camera that fails (the SIYI ZR30 stamps 1/30 s per frame at 24.85 fps) stays on arrival time.
   The CSV's `source` column says which each row has: `rtp_ntp`, or `system` for arrival and for the
   second or so of moving over. `system_ns` is always the arrival time.

## Pipeline

```
Aravis stream ─► [feeder: read frame_id + PTP ChunkTimestamp; set PTS = ts−base; write CSV row]
                       │ (custom appsrc, ~Python)
                       ▼
                     appsrc ─► tee ─┬─► recorder (lossless, temporal) ─► splitmuxsink .mkv + .csv/.json
                                    ├─► plugin transport (JP7: unixfd · JP6: shm + x-cam-frame header) ─► plugins
                                    ├─► (optional) raw video/x-raw shm endpoint ─► generic tools
                                    └─► webrtcsink (lossy, low-latency) ─► remote viewers
```

## Key decisions (and why)

- **Custom Aravis `appsrc`, not the stock `aravissrc` element.** `aravissrc` exposes neither
  `frame_id` nor chunk data and recycles the `ArvBuffer` internally before any downstream probe can
  read it; its PTS is only a relative camera-time delta. So a ~30-line Python feeder pops Aravis
  buffers, reads `frame_id` + `ChunkTimestamp`, stamps PTS, and pushes into a standard `appsrc`.
  Everything after that is ordinary GStreamer. (This is *not* a compiled custom plugin.)

- **Timestamp source ladder + provenance.** Primary = PTP `ChunkTimestamp` (parsed from GVSP chunk
  data); fall back to the Aravis camera-clock (`arv_buffer_get_timestamp`) then host arrival time.
  The chunk timestamp is used **whenever chunk data is available** — PTP-lock is *provenance*
  (recorded as `ptp_synced` in the sidecar: is it wall-clock, or a free-running camera counter?).
  Every CSV row logs all three candidate timestamps (`chunk_ns`/`camera_ns`/`system_ns`) so
  post-processing can see the arrival jitter we're avoiding.

- **Lossless recording — the central tension.** {lossless + temporal + hardware + >8-bit} cannot all
  hold at once on Orin. HW lossless (`nvv4l2h265enc enable-lossless`, NV24/YUV444, bit-exact, with
  temporal P/B frames) is **8-bit only**. For 10/12-bit you go CPU: `x265 --lossless` (temporal,
  throughput-limited at 4K) or **FFV1** (lossless, high-bit-depth, but **intra-only**). The recorder
  is therefore **pluggable/auto-selecting**: 8-bit → HW HEVC-lossless (default), >8-bit → FFV1, with
  x265 as an explicit (8-bit-only) CPU-temporal option. Encoder elements are **probed at build time**:
  a missing NVENC (x86 dev box, container without the L4T stack) falls back to FFV1 with a warning
  instead of failing the pipeline, and >8-bit through x265 falls back to FFV1 rather than silently
  dropping sensor bits. A mono/Bayer mosaic rides in the Y plane of NV24, pinned to full range so the
  conversion is a verbatim copy (`formats.LUMA_COLORIMETRY`; unpinned, GStreamer's default is limited
  range above 576 rows); the pin and the Bayer pattern are recorded in the sidecar. FFV1 is run **multi-threaded across slices** — single-
  threaded it caps ~27 fps for 16-bit 640×512 on an Orin core, which stalled a 60 fps thermal recorder
  until sliced. (NVENC lossless validated bit-exact on a JP7.2 Orin AGX at 512×512 — see
  [jetpack7-bringup.md](jetpack7-bringup.md); at 2448×2048 on R39 with the full-range pin; JP6 pending.)

- **Transport = shm + a 36-byte header (`application/x-cam-frame`).** GStreamer's `shmsink`/`shmsrc`
  transmit **only raw bytes** — PTS, DTS, and all `GstMeta` are dropped across the process boundary
  (confirmed at source level). So per-frame metadata (absolute timestamp, frame_id, geometry,
  provenance) travels in a fixed header prepended to each frame; the consumer parses it and stamps
  its messages. This makes the payload a *custom* format — a generic `video/x-raw` tool can't read it.
  That's an inherent shm limitation (a generic consumer would get arrival-time anyway), so: our
  plugins know the header; for generic tools there's an **optional clean `video/x-raw` shm endpoint**;
  and the real interop surface is the **egress layer** (WebRTC / Zenoh), not raw shm. The clean
  "standard payload + metadata together" **shipped with `unixfd`** (GStreamer ≥1.24): on JP7 the
  plugin endpoint is a `unixfdsink` carrying native caps with `frame_id`/capture-ns in the buffer
  fields, and it **replaces** the header endpoint there — `pipeline.build()` probes for `unixfdsink`
  and picks per host, JP6 keeps shm+header (implemented + validated 2026-06-04; see
  [unixfd-migration.md](unixfd-migration.md)). **Zenoh attachments** remain the future network-capable
  step — the transport is a swappable sink so that upgrade stays localized.

- **Language: Python core + C++ ROS2 bridge.** GStreamer is C; you build/control pipelines from any
  binding. Standard elements run in C regardless of host language; only `appsrc`/`appsink`/pad probes
  run *your* code per-frame. Python (PyGObject) is gentle and fine at typical GigE rates and doesn't
  affect timestamp accuracy (the value is the camera's). The ROS2 bridge is C++ (`rclcpp`) for
  performance and because it's a separate process anyway. Port the core to C++ later only if
  profiling on hardware demands it.

- **Plugin hosting & the per-sensor supervisor.** "Plugin = appsink" regardless of where it runs —
  a separate-container plugin is just an appsink behind a transport. Two independent dials: *language*
  (Python/C++) and *isolation* (thread / process / container). A worker thread survives soft failures
  but **not a hard crash** (segfault kills the process); only a separate **process** firewalls that —
  and hard isolation ⟹ process ⟹ (cheap, because rate-limited) IPC. So: one **container per sensor**;
  a config-driven **supervisor** (`supervisor.py`, under `tini`/`--init`) spawns the core + lightweight
  in-image plugins as managed processes; heavy plugins (ROS2/DDS) run as **sibling containers**
  sharing the shm transport (`ipc: host` + a socket volume). Same plugin code either way.

- **Config-driven multi-sensor orchestration (`cam-up` + Compose `include`/profiles).** Deployment is
  driven by one **sensor config** (`config/sensors/<name>.yaml`) — never hand-edited compose. `cam-up`
  reads the config and turns its enabled `isolation: container` plugins into Compose **profiles**; each
  heavy plugin owns a `plugins/<x>/compose.yml` fragment that the top compose pulls in via **`include`**
  (Compose ≥ 2.20, verified present on JP6's `docker compose` v2). A plugin is thus added to a sensor by
  flipping `enabled` in the config, and the compose files stay static — **no generated compose artifact**
  (a step the user explicitly didn't want). The `plugins[]` list now feeds two consumers, split by
  `isolation`: `process` → the in-image supervisor; `container` → a compose profile (the supervisor skips
  those). **Multiple cameras** run the same files as separate Compose **projects** (`cam-up cam_a` /
  `cam_b`), each with its own project name, shm volume, ROS namespace, and signalling port derived from
  the config; because GigE forces host networking, those ports/topics must be namespaced per camera.
  **shm is a host-level interface, not pod/project-scoped:** a stable **external** named volume
  (`cam_<name>_sock`) + `ipc: host` lets any other sensor/autonomy stack read a sensor's frames by
  mounting that volume + `--ipc=host` (validated: a container in neither project read cam_a's stream).
  Podman pods were weighed and rejected for exactly this reason — pod-scoped IPC would wall the shm off
  from other stacks. `service: camera-service` in each config is the routing hook for a future machine-level
  launcher (scan `config/sensors/`, dispatch each to its stack); `cam-up` is deliberately the reusable
  per-sensor unit that layer would call. A dev override (`docker-compose.dev.yml`, `cam-up --dev`) swaps
  the l4t core for the `cam-dev` image so the whole model runs on a laptop/CI.

- **Camera reconnect/backoff (a watchdog + a backoff thread, not a pipeline restart).** A GigE camera
  dropping off the link is the most common field failure, so the core recovers without dying or
  corrupting the recording. The validated signal-driven feeder is kept; reconnect is *additive*: a 1 Hz
  watchdog on the main loop trips on either the Aravis `control-lost` signal or "no buffer for
  `reconnect_timeout_s`" and spawns a backoff thread that re-opens the camera (exponential, capped).
  Crucially the **GStreamer pipeline stays PLAYING** throughout — the live `appsrc` just idles — so the
  recording isn't finalized and shm consumers keep their connection; only the camera half is rebuilt.
  Two subtleties the container test surfaced: (1) the **old stream's GVSP receive socket must be released
  before reopen** (drop + gc the old stream/camera) or the new stream binds nothing and gets no frames —
  the bug showed up as a *second* disconnect 3 s after a "successful" reconnect; (2) a reconnected camera's
  clock can **reset**, so a **monotonic-PTS guard** rebases the PTS to stay strictly increasing for the
  muxer — the true (possibly discontinuous) timestamp is still logged per-frame in the sidecar CSV, so
  absolute time stays recoverable. Validated with the GVSP emitter killed + restarted mid-stream
  (`reconnect_test.sh`): detect → back off → reconnect → frames resume (336 recorded across the outage) →
  valid lossless recording, process never dies.

- **"rig-compatible" launcher contract (vehicle-level orchestration, one-way dependency).** A separate
  machine-level tool, **`rig`**, brings up every sensor stack on one vehicle by looping over a manifest
  and DELEGATING to each service's own per-sensor launcher — it never reimplements per-stack logic.
  camera-service is one such service and **`cam-up` is its launcher** — and the exemplar of the contract
  (read one config → derive instance identity → select+parameterize a STATIC compose via profiles →
  create the external shm volume → run it). The dependency is strictly **one-way**: rig depends on this
  repo; this repo stays fully usable standalone and never imports or knows about rig. `cam-up` stays
  camera-specific (it only brings up camera stacks; it is not generalized to other services). The
  contract is four small things:
  (1) `cam-up <config> {up -d | down | ps | logs | config}` operates on ONE sensor config;
  (2) the config may live at an **arbitrary host path** — for EVERY config (in-repo or external) a
  small overlay (`docker-compose.external-config.yml`) bind-mounts the single (self-contained) file at
  an absolute in-container path (`/run/cam-sensor.yaml`), pointing `CAM_CONFIG` there — outside the
  image's `/app` tree. One file bind is the artifact's whole config surface: no directory binds into
  the repo (`rig certify` flags those — `rig bake` would freeze the repo path into the artifact). One
  file suffices because a sensor config is self-contained (`load_config` reads one YAML + dataclass
  defaults; it doesn't merge `camera.yaml`);
  (3) the ros2-bridge passes through **`ROS_DOMAIN_ID` / `RMW_IMPLEMENTATION`** so every stack shares one
  ROS 2 graph (rig exports them; the defaults — domain 0, **`rmw_zenoh_cpp`** discovering via a shared
  per-host `rmw_zenohd` router (`cam-up --zenohd` / `tools/zenohd.sh`; rig runs it in prod) — are correct
  standalone too; FastDDS stays selectable via `RMW_IMPLEMENTATION`. Zenoh also clears a FastDDS
  default-config bottleneck on large image messages — full-rate full-res color vs a few Hz);
  (4) a repo-root **`rigging.yaml`** descriptor tells rig how to invoke the launcher (logical verbs →
  compose subcommands, `ros_distro`) — descriptive metadata only, not code this repo runs.
  A core-driver **HEALTHCHECK** (the shm transport socket exists) makes `rig status` (= `docker compose
  ps`) report real health instead of "n/a". Invariants kept throughout: `ipc:host` + the external
  `cam_<name>_sock` volume + host networking, so other stacks still read a camera's frames by mounting
  that volume + `--ipc=host`; static compose + profiles (no generated compose, no pod-scoping).

- **SEI timestamp injection — considered, declined as primary.** `user_data_unregistered` SEI is the
  standards-correct in-bitstream hook and is lossless-safe (non-VCL), but `nvv4l2*` can't inject
  arbitrary SEI (NVENC-SDK path is Thor/JP7 only), no off-the-shelf GStreamer element inserts it, and
  ffmpeg's `hevc_metadata` has no SEI option. It's also stripped by any re-encode. The CSV sidecar is
  simpler, universal, and we'd keep it regardless — so SEI would be pure addition. For the **streaming**
  path use an **RTP header extension** (abs-capture-time / RFC 6051 `rtphdrextntp64`), not SEI.

- **WebRTC egress via `webrtcsink` (gst-plugins-rs), built from source.** `webrtcsink` isn't packaged
  for Ubuntu — it's the Rust `gst-plugin-webrtc`, built with `cargo cinstall` in the plugin image
  (LTO off to dodge the Docker OOM-on-link; shared objects only, no debug info). It takes **raw video and encodes
  internally** — zerolatency/CBR/keyframe tuning, GCC congestion control, FEC/RTX, multi-viewer
  fan-out — so the bridge just feeds it frames; no hand-rolled encoder. It runs as a **sibling
  container** consuming the **plugin endpoint** (unixfd on JP7; shm+36-byte-header on JP6, with a
  python appsink→appsrc pump stripping the header — the raw shm endpoint remains only as the
  `CAM_TRANSPORT=shm-raw` escape hatch), because the Rust toolchain doesn't belong in the core image;
  same model as ros2-bridge. Consuming the plugin endpoint means geometry/format self-describe on
  both platforms AND the absolute capture timestamp survives onto the buffers (`offset_end`), which
  feeds the bridge's capture→encode latency metrics/overlay. Two non-obvious gotchas the container
  tests caught: (1) webrtcsink/ webrtcsrc need the **GStreamer libnice elements**
  (`gstreamer1.0-nice`, a separate package from the libnice C library) or `webrtcbin` fails ICE with
  "libnice elements are not available"; (2) buffers need **valid PTS** (which RTP needs; shm drops
  them — the header pump restamps from the capture time, the raw hatch falls back to
  `shmsrc do-timestamp=true` arrival time) and must be **converted to I420** before webrtcsink (the
  encoders want YUV, not a mono camera's GRAY8). Without either, the producer reaches PLAYING but
  never announces a negotiable stream, so a consumer's `connect-to-first-producer` silently never
  latches. Validated headlessly (no browser) via a `webrtcsink → gst-webrtc-signalling-server →
  webrtcsrc` loopback. Carrying the capture PTP time onward **to the viewer**
  (`webrtcsink do-clock-signalling=true` + the `ntp-64` RTP header extension →
  `GstReferenceTimestampMeta` on a `webrtcsrc` consumer) is the remaining future upgrade — the
  in-bridge half (capture time on the buffers) is done.

- **Lifecycle: standby / active, with the recorder as a per-session pipeline.** Rig services come up
  in a *ready* state and are switched *active* by an orchestrator, so the core has two steady states,
  named after ROS 2 managed-node lifecycle so a ROS-side proxy is a mechanical translation: **inactive**
  (camera streaming, plugin transport + preview live, recorder off) and **active** (+ an open recording
  session). What made this cheap is that the recorder was already fed by a private `appsrc` in two of
  its three wirings (CFA-tiled, stream-copy); it is now *always* fed that way, from **a separate
  `Gst.Pipeline` built per session** (`session.py`) and finalized with exactly the process-shutdown
  sequence scoped to one object (stop feeding → EOS → wait for *that* bus's EOS → NULL). The main
  pipeline is never touched by a transition — no tee request pads, no blocking probes: EOS on one tee
  branch is swallowed by the bin's aggregation (the socket sinks never EOS), so a removable recorder
  *bin* would need probes inside splitmuxsink plus a blocking probe + release + removal in PLAYING —
  the class of "what is still running, who joins it" code #47 exists to close. Each session gets its
  own run-stamped prefix, `SidecarWriter` (single-use thread; truncates on open) and a **delta** of the
  process drop counters (the process counters never reset — they are the live link-health signal and
  must keep seeing gaps while inactive); `_pts_for`'s process-wide time base is untouched, so a session
  opened an hour in starts at PTS≈3600 s — what segment 00001 of every run already looks like — and
  the CSV↔mkv join stays exact (the header records `first_pts_ns`; `offset-to-zero` would break the
  join). Stream-copy H.264/H.265 sessions **gate on a sync point** (`keyframe.py`, a byte-level
  IDR/IRAP check on the delivered bytes + caps string): a parser does not drop pre-IDR data, so an
  ungated session's segment 00000 would start on P-frames no decoder can render. Finalization is a
  bounded *synchronous* drain on the main loop (data flow lives in GStreamer threads, so the
  transport never stalls) — it removes the quit-vs-drain race instead of coordinating it, and keeps the
  clean-stop chain inside the supervisor's `CORE_STOP_GRACE_S`. **A recording disk that stops answering
  cannot hold up a stop**: a write to it blocks inside the kernel and cannot be cancelled, so each session
  is closed on a thread of its own and given up on after `SESSION_CLOSE_S` (9 s). `deactivate` then
  reports the session as truncated, with an error; `activate` is refused until that thread returns; a stop
  goes on to release the camera, spends what is left of its budget waiting for the disk, and exits 1 if it
  never came back. The sidecar JSON is replaced, never rewritten in place, so a disk that is full at close
  leaves the header written at the start. **Rows without padding**: GStreamer takes the rows of a frame to
  be padded to 4 bytes, cameras do not pad them, and at a width where that matters (8-bit at 1626, 16-bit
  at 641) an element handed such a frame writes a blank one and only warns. The core attaches the real row
  layout to the frames it records and previews (`video_layout.py`), and drops a frame that is too short to
  be whole, counting it as a recording loss. A layout cannot leave the process (unixfd and shm carry only
  bytes and caps), so on the live outputs the rows themselves are padded ([TRANSPORT.md](TRANSPORT.md)).
  A recorder ERROR ends the *session*,
  not the process — unless the deployment has no control plane and booted active, where nothing could
  ever re-activate it and today's "disk full must not look clean" non-zero exit is kept. Boot state:
  `control.initial_state` (default `active`, so every existing config and smoke is unchanged);
  a **crash restart resumes the last commanded state** (a file in the per-sensor socket volume, which
  outlives the container) while a **deliberate stop forgets it** (`down`/`up` boots from config).
  SIGUSR1/SIGUSR2 are the permanent zero-dependency local control; the zenoh control plane rides on
  the same `Lifecycle` policy object. Validated by `lifecycle_test.sh` (inactive boot feeds consumers
  and records nothing; two USR1/USR2 cycles → two finalized runs, the first split on splitmuxsink's
  threshold, not per keyframe; KILL → resumed active) and `usb_test.sh`'s mid-stream H.264 session.
  **The control plane is a native Zenoh keyspace** ([LIFECYCLE.md](LIFECYCLE.md):
  `fleet/<vehicle>/svc/<instance>/lifecycle` = liveliness token + descriptor queryable,
  `…/change_state` queryable, `…/state` publisher; JSON payloads), lifted from the media-discovery
  advertiser's fail-safe session discipline. Zenoh because the dashboard already speaks plain Zenoh
  (`zenoh-ts`) and the ROS graph rides `rmw_zenoh`, so one wire reaches both; a *native* keyspace rather
  than impersonating an `rmw_zenoh` lifecycle node because rmw_zenoh's key-expression / attachment /
  liveliness formats are unversioned internals (the ROS *names* are kept so an `rclpy` proxy is
  mechanical); rather than a unix socket or HTTP because those reach neither the dashboard nor the
  fleet. **Peer mode, no router required**: multicast scouting finds a stock `zenohd` /
  `zenoh-bridge-remote-api` (the dashboard's backend), the explicit default endpoint reaches
  `rmw_zenohd` (which disables scouting), and `connect/timeout_ms` is made finite — the stock peer
  default (`-1`) would block `open()` until a router appeared; with it finite the endpoints retry in the
  background and any start-up order works. `change_state` queries are marshalled onto the GLib main
  loop and answered when the transition *completes*, so an orchestrator's ack means the files are
  closed. Validated peer-to-peer in a container with no zenohd anywhere (the probe stands in for the
  router at `tcp/localhost:7447`): presence, descriptor, activate/deactivate round-trips with a
  recorded + finalized session, a refused bad transition, state publications, DELETE on a clean stop.

- **Zenoh as the future data fabric.** Eclipse Zenoh (mature, v1.x; pub/sub, same-host SHM with
  transparent network fallback, per-message "attachments" ideal for ts+frame_id; `rmw_zenoh` is a
  Tier-1 ROS2 RMW). It slots into the plugin contract as just-another-transport (replacing shm+header)
  and is complementary to WebRTC (Zenoh = machine data fabric; WebRTC = human viewing). The GStreamer
  Zenoh element (`gst-plugin-zenoh`) exists but is experimental → for production, `appsink` → Zenoh
  client `put`. Not adopted yet; the swappable transport keeps it a clean future option.

## Platform constraints (hard facts that shaped the design)

- **Aravis / camera quirks:** cameras vary, so the driver handles the common ones generically (FLIR
  cited as a frequent example). Some cameras expose PTP via the legacy `GevIEEE1588*` names rather than
  SFNC `Ptp*` — we try both. Aravis **cannot decode** vendor-proprietary on-camera compression or
  standard GEV JPEG/H.264 payloads → run uncompressed on the wire (`ImageCompressionMode=Off`, jumbo
  frames). Need **Aravis ≥0.8.23** (prefer ≥0.8.32) for extended-chunk support. `arv_buffer_get_data()` returns image **+ chunks**
  when chunk mode is on — slice to the image size (a real bug the chunk emitter test caught).
- **Jetson encode:** Orin HW lossless is **8-bit only** (no 10/12-bit HW lossless, no AV1 lossless).
  Orin Nano has **no NVENC** (software only); AGX Orin / Orin NX have it. Both Orin and **Thor** keep
  NVENC+NVDEC (the "Blackwell removed NVENC" rumor is about datacenter GPUs); **Thor removes AV1 hardware
  encode** → design on HEVC/H.264. Use `--runtime=nvidia` (not `--gpus=all`).
- **JetPack generations (updated 2026-06 — this corrects an earlier "JP7 = Thor only" assumption).**
  **JP6** = L4T r36.x / Ubuntu 22.04 / GStreamer 1.20 / CUDA 12. **JP7** = Ubuntu 24.04 / GStreamer 1.24 /
  CUDA 13 — and as of **JP7.2 (~June 2026, L4T r39.x)** it runs on the **AGX Orin / Orin NX**, not just
  Thor. On Orin the GPU arch stays **sm_87** (Ampere) under JP7, so the **sm_110 rebuild is a Thor
  (Blackwell) concern**, not an Orin one. JP7 also flips two things from "later" to "available on the Orin
  today": **`unixfd`** (GStreamer ≥1.24 — carries PTS/meta natively, so the 36-byte header becomes optional
  for same-host consumers) and **`nvunixfd` zero-copy GPU sharing** across containers (the original
  zero-copy goal — no longer Thor-gated).
- **Containers on Jetson:** on **JP6**, `nvv4l2*`/`nvvidconv` are injected from the host BSP via the nvidia
  runtime's CSV mounts → the base must be an L4T r36 base (the slim **`l4t-base:r36.x`** — we use no CUDA
  SDK, so `l4t-jetpack`'s ~14 GB is pure waste) and the container's GStreamer is pinned to 1.20. **JP7**
  moved to a **cloud-native** model: a plain **`ubuntu:24.04`** base with the multimedia stack injected via
  **CDI** (`nvidia-ctk cdi generate` + `--device nvidia.com/gpu=all`) — confirmed on a JP7.2 Orin; no CUDA
  base needed (NVENC is v4l2). See [jetpack7-bringup.md](jetpack7-bringup.md); the software (FFV1) path
  needs neither. Whether JP6 can ALSO run the modern userspace (a 26.04 / GStreamer 1.28 container with
  the r36 stack injected) is the [jp6-modern-userspace](jp6-modern-userspace.md) experiment (branch
  `jp6-modern`: the `jp6m` images, an on-host probe, a test plan). Either generation: GigE needs **host networking** (the `docker0` bridge
  breaks Aravis discovery) and **no `/dev` passthrough**; PTP daemons run on the host (shared `CLOCK_REALTIME`).

## Testing strategy

The data path is validated by **actually running it in containers** (no Jetson/camera needed). The
hard part — exercising the real Aravis **chunk-parse** path — the stock fake camera can't do (no chunk
support). So `tools/gvsp-chunk-emitter/` **patches Aravis** to emit real GVSP chunk data and to replay
known frames+timestamps, enabling a full **input→output round-trip** that proves lossless recording
(random-noise frames, bit-exact) + timestamp fidelity. See ROADMAP for the test inventory.

- **Playback sources: frame-level replay at the `Source` seam, not device emulation.** Two sources
  re-run the service against previously captured data: `replay` (a recorded run — splitmuxsrc over the
  `.mkv` parts + the sidecar CSV re-stamping every frame with its ORIGINAL FrameStamp, so provenance
  survives and lossless runs roundtrip bit-exact; stream-copy runs re-deliver the original bitstream)
  and `pcap` (a Wireshark/usbmon capture of a USB UVC camera, reassembled by a pure-stdlib parser —
  pcap/pcapng containers, ISO/bulk URBs, the UVC payload FID/EOF state machine — into frames stamped
  with the capture timestamps). Device-level alternatives (v4l2loopback, USB gadget emulation) were
  declined: they need kernel modules and root, don't run in the dev container, and lose per-frame
  timestamp fidelity — while everything downstream of the `Source` seam is already the *real* code
  under test. GVSP *packet*-level replay stays the chunk emitter's job (it exercises the Aravis
  receive path, which frame-level replay deliberately bypasses). Both sources pace to the data's own
  timeline (`speed`/`loop`/`retime`), and a finite source ends the run cleanly: the pipeline watchdog
  sees `finished`, EOSes, finalizes the recording, exits 0.
