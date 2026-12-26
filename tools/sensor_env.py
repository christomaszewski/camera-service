#!/usr/bin/env python3
"""Turn one sensor config (YAML) into the env that `cam-up` hands `docker compose`.

The sensor config is the single source of truth. This *selects and parameterizes* — it does not
generate a compose file. It emits `KEY=value` lines:

  COMPOSE_PROJECT_NAME   inherited if set (rig owns it), else cam_<name>  (isolates one sensor's stack)
  COMPOSE_PROFILES       <enabled container plugins, comma-separated>
  CAM_INSTANCE          <name>                 (ROS namespace, labels)
  CAM_SOCK_VOLUME       cam_<name>_sock       (stable shm volume name; other stacks attach to it)
  + per-plugin env       (ros2 topic/frame_id/encoding/debayer/publish_rate + zenoh shm knobs,
                         webrtc geometry/port), PLUS any
                         UPPERCASE plugin param passed through VERBATIM as an env var (e.g.
                         CAM_WEBRTC_MAX_BITRATE) -- so any bridge knob is YAML-settable without editing this.

Only plugins with `isolation: container` become compose profiles; `isolation: process` plugins are
the supervisor's (in-image) and are ignored here.

Uses PyYAML when it's importable; otherwise falls back to a tiny built-in parser that covers the
(simple, fixed) sensor-config schema, so a vehicle host needs nothing but stock python3.
"""
import json
import os
from pathlib import Path
import re
import shlex
import sys

try:
    import yaml
    _HAVE_YAML = True
except ImportError:  # pragma: no cover
    _HAVE_YAML = False

_BAYER = {"RG": "rggb", "GR": "grbg", "GB": "gbrg", "BG": "bggr"}

# Passthrough keys must look like env-var names, and must not be able to hijack the derived
# per-sensor identity (compose project/profiles/volume, device mapping) or the shell/cam-up
# environment itself. Friendly per-plugin defaults (CAM_WIDTH, CAM_ROS_TOPIC, ...) stay
# overridable by design.
_ENV_KEY = re.compile(r"[A-Z][A-Z0-9_]*\Z")
_RESERVED_KEYS = {
    "COMPOSE_PROJECT_NAME", "COMPOSE_PROFILES", "CAM_INSTANCE", "CAM_SOCK_VOLUME",
    "CAM_SOURCE_TYPE", "CAM_DEVICE", "CAM_CONTROL_DEVICE", "CAM_CONFIG", "CAM_NETWORK", "CAM_PLATFORM",
    "CAM_INPUT_SRC", "CAM_INPUT_DST", "CAM_INPUT_ROOT", "CAM_INPUT_DIR",   # the playback input
    #                              bind -- a YAML param must never be able to mount a host path
    "PATH", "HOME", "SHELL", "IFS", "TMPDIR", "PYTHONPATH", "LD_LIBRARY_PATH", "LD_PRELOAD",
}
_RESERVED_PREFIXES = ("RIG_",)   # rig-owned host facts (data dir, image tag) -- never per-sensor YAML


def bayer_pattern(pixel_format: str) -> str:
    """The 4-letter GStreamer Bayer pattern (rggb/grbg/gbrg/bggr) for a Bayer pixel_format, else ''
    (mono/unknown). The webrtc-bridge uses it to debayer a CFA preview to color (video/x-bayer !
    bayer2rgb): on JP7/unixfd the stream caps already carry it, on JP6/raw-shm run.sh applies it."""
    pf = pixel_format or ""
    if not pf.startswith("Bayer") or len(pf) < 7:
        return ""
    return _BAYER.get(pf[5:7].upper(), "")


def ros_bayer_encoding(pixel_format: str) -> str:
    """ROS image encoding for a Bayer pixel format, so the ros2-bridge labels the raw mosaic and a
    downstream image_proc can debayer it. Returns '' for mono/unknown -> the bridge derives
    mono8/mono16 from the frame header instead."""
    pat = bayer_pattern(pixel_format)
    if not pat:
        return ""
    pf = pixel_format or ""
    return "bayer_" + pat + ("16" if any(t in pf for t in ("16", "12", "10")) else "8")


_LIVE_BLOCKS = ("gige", "usb", "rtsp")       # a live camera names its pixel_format in its own block
_PLAYBACK_TYPES = ("pcap", "replay")         # that camera's data, played back from the host


def replay_pixel_format(src):
    """Prefer readable selected sidecars: a proxy can differ from the live camera's format."""
    if not src.get("path"):
        return ""
    path = Path(src["path"])
    if path.is_dir():
        names = src.get("sessions") or ([src["run"]] if src.get("run") else None)
        if names is not None and not isinstance(names, list):
            return ""
        headers = [path / (name + ".json") for name in names] if names else [
            p for p in path.glob("*.json") if p.with_suffix(".csv").is_file()]
    else:
        headers = [path if path.suffix == ".json" else Path(str(path) + ".json")]
    formats = set()
    for header in headers:
        try:
            data = json.loads(header.read_text())
            fmt = data.get("pixel_format")
            if not isinstance(fmt, str) or not fmt:
                return ""
            if fmt == "GRAY8" and data.get("bayer_pattern") in _BAYER.values():
                fmt = "Bayer" + next(k for k, v in _BAYER.items() if v == data["bayer_pattern"]) + "8"
            formats.add(fmt)
        except (OSError, ValueError, AttributeError):
            return ""  # container-only paths still use the configured source hints
    return formats.pop() if len(formats) == 1 else ""


def source_pixel_format(cfg, stype):
    """The camera pixel_format the bridges label the stream with (-> CAM_ROS_ENCODING / CAM_BAYER).

    A LIVE source names it in its own block (rtsp never does: '' -> the mono path; its format
    comes off the decoded stream). A PLAYBACK source is that camera's data played back: `pcap`
    pins the format in its own block, but `replay` reads it from the recording's sidecar, so the
    replay: block has no pixel_format at all. Read selected sidecars when available on the host:
    debayered proxies carry color and must not inherit the live camera's Bayer hint. Otherwise
    the bridges still need the launch-time hint
    (on the JP6 frame header a Bayer mosaic rides as plain GRAY8; only CAM_BAYER /
    CAM_ROS_ENCODING relabel it -- docs/unixfd-migration.md). `rig replay` renders the instance's
    OWN yaml with `camera.type: replay` patched on top, so the camera's live block -- and its
    pixel_format -- is still in the file: a playback block that names no format INHERITS it from
    the other source blocks (gige/usb/rtsp first, then pcap for a replay of a capture-fed run).
    Only a playback source inherits, and the active block always wins: a live rtsp camera beside
    a stale gige: block stays mono, and a pcap pinned GRAY8 is GRAY8 whatever gige: says."""
    src = cfg.get(stype) or {}
    if stype == "replay":
        recorded = replay_pixel_format(src)
        if recorded:
            return recorded
    pf = str(src.get("pixel_format") or "")
    if pf or stype not in _PLAYBACK_TYPES:
        return pf
    found = []                                   # (block, pixel_format) of every other source block
    for block in _LIVE_BLOCKS + _PLAYBACK_TYPES:
        if block == stype:
            continue
        other = cfg.get(block) or {}
        opf = str(other.get("pixel_format") or "") if isinstance(other, dict) else ""
        if opf:
            found.append((block, opf))
    if not found:
        return ""
    if len({opf for _, opf in found}) > 1:
        sys.stderr.write(f"sensor_env: {stype} names no pixel_format and the file's other source "
                         f"blocks disagree ({', '.join(f'{b}: {p}' for b, p in found)}); labeling "
                         f"the stream {found[0][1]} ({found[0][0]})\n")
    return found[0][1]


def _scalar(tok):
    """Resolve a YAML scalar the way safe_load would for the value kinds our configs use."""
    t = tok.strip()
    if t == "" or t in ("~", "null", "Null", "NULL"):
        return None
    if len(t) >= 2 and t[0] in ("'", '"') and t[-1] == t[0]:
        return t[1:-1]
    low = t.lower()
    if low in ("true", "yes", "on"):
        return True
    if low in ("false", "no", "off"):
        return False
    try:
        return int(t)
    except ValueError:
        pass
    try:
        return float(t)
    except ValueError:
        pass
    return t


def _decomment(raw):
    """Strip a full-line or ` #...` inline comment (our configs never put '#' inside a value)."""
    if raw.lstrip().startswith("#"):
        return ""
    h = raw.find(" #")
    return (raw[:h] if h != -1 else raw).rstrip()


def _load_fallback(text):
    """Stdlib-only parser for OUR sensor-config subset, used only when PyYAML is absent: top-level
    `name`, the source maps (`camera`/`gige`/`usb`/`rtsp` + the playback `pcap`/`replay`: flat
    scalars and replay's session list -- `path` drives the input bind, sidecars/`pixel_format`
    the bridges' label), and a `plugins`
    list of maps with scalar keys + a nested `params` map. Indent-width agnostic; '#' comments;
    scalar leaves. NOT general YAML."""
    cfg = {"name": None, "camera": {}, "gige": {}, "usb": {}, "rtsp": {}, "pcap": {}, "replay": {},
           "plugins": []}
    section = None       # current top-level section name
    cur = None           # current plugin map
    key_indent = None    # indent of the current plugin's direct keys
    in_params = False
    replay_sessions = False
    for raw in text.splitlines():
        line = _decomment(raw)
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        s = line.strip()

        # A plugins list item may sit at column 0 ("- name: ros2-bridge" flush with `plugins:`):
        # that is how PyYAML dumps a sequence under a map -- and rig renders every instance
        # config that way -- while hand-written configs indent it. Both are the same list.
        if indent == 0 and not (section == "plugins" and s.startswith("- ")):
            cur = None; key_indent = None; in_params = False   # top-level: a `key:` section, or a scalar
            replay_sessions = False
            if s.endswith(":"):
                section = s[:-1].strip()
            else:
                section = None
                k, _, v = s.partition(":")
                if k.strip() == "name" and v.strip():
                    cfg["name"] = _scalar(v)
            continue

        if section in ("camera",) + _LIVE_BLOCKS + _PLAYBACK_TYPES:   # flat scalar keys (type,
            #                                                            pixel_format, path, ...)
            if section == "replay" and s == "sessions:":
                cfg[section]["sessions"] = []
                replay_sessions = True
                continue
            if replay_sessions and s.startswith("- "):
                cfg[section]["sessions"].append(str(_scalar(s[2:])))
                continue
            replay_sessions = False
            k, _, v = s.partition(":")
            if v.strip():
                cfg[section][k.strip()] = _scalar(v)
            continue
        if section != "plugins":                         # ignore recording/transport/etc. bodies
            continue

        if s.startswith("- "):                           # new plugin list item
            cur = {"params": {}}
            cfg["plugins"].append(cur)
            key_indent = None; in_params = False
            rest = s[2:].strip()
            if ":" in rest:
                k, _, v = rest.partition(":")
                cur[k.strip()] = _scalar(v)
            continue
        if cur is None:
            continue
        if key_indent is None:
            key_indent = indent
        if indent > key_indent:                          # deeper than plugin keys -> a params entry
            if in_params:
                k, _, v = s.partition(":")
                cur["params"][k.strip()] = _scalar(v)
            continue
        in_params = False                                # a direct plugin key
        k, _, v = s.partition(":")
        k = k.strip()
        if k == "params" and v.strip() == "":
            in_params = True
        else:
            cur[k] = _scalar(v)
    return cfg


def _flag(value, default):
    """A boolean setting as the core reads it (config.parse_bool): null is the default, and a quoted
    "false" is false."""
    if value is None:
        return default
    return str(value).strip().lower() not in ("false", "no", "off", "0")


def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: sensor_env.py <sensor-config.yaml>\n")
        return 2
    with open(sys.argv[1]) as f:
        text = f.read()
    cfg = (yaml.safe_load(text) or {}) if _HAVE_YAML else _load_fallback(text)

    name = str(cfg.get("name") or "camera")
    cam = cfg.get("camera") or {}
    stype = str(cam.get("type") or "gige")           # general `camera.type` selects the source block
    src = cfg.get(stype) or {}                        # the active source block (gige/usb/rtsp/pcap/replay)
    pixfmt = source_pixel_format(cfg, stype)          # for Bayer derivation ('' = mono path; a playback
    #                                                    source inherits the live block's -- see the helper)
    plugins = [p for p in (cfg.get("plugins") or [])
               if isinstance(p, dict) and p.get("name")
               and _flag(p.get("enabled"), True)
               and str(p.get("isolation") or "process") == "container"]
    by_name = {p["name"]: (p.get("params") or {}) for p in plugins}

    env = {
        # An orchestrator (rig) owns the compose project name and exports COMPOSE_PROJECT_NAME per call
        # (<name>-vehicle-<id>); honor it. cam_<name> is the standalone fallback only.
        "COMPOSE_PROJECT_NAME": os.environ.get("COMPOSE_PROJECT_NAME") or f"cam_{name}",
        "COMPOSE_PROFILES": ",".join(p["name"] for p in plugins),
        "CAM_INSTANCE": name,
        "CAM_SOCK_VOLUME": f"cam_{name}_sock",
        "CAM_SOURCE_TYPE": stype,
    }
    # A real (non-fake) USB source needs its v4l2 device mapped into the core container -- cam-up reads
    # CAM_DEVICE to apply docker-compose.usb.yml (gige/rtsp need no device, so it's absent for them).
    if stype == "usb" and not _flag(src.get("fake"), False):
        env["CAM_DEVICE"] = str(src.get("device", "/dev/video0"))
        # ...and its COMMAND channel when the config names one (usb.control_device, e.g. the FLIR
        # Boson's serial port): cam-up reads CAM_CONTROL_DEVICE to apply docker-compose.control.yml.
        # Same self-map, same no-probe rule as CAM_DEVICE.
        ctl = str(src.get("control_device") or "").strip()
        if ctl:
            env["CAM_CONTROL_DEVICE"] = ctl
    # A playback source (pcap/replay) reads its data from the host -- cam-up reads CAM_INPUT_SRC to
    # apply docker-compose.input.yml. Two shapes, matching config.resolve_input_path:
    #   ABSOLUTE path in the config -> bind that exact path to ITSELF (host == container), so the
    #     config names one true path and `rig bake` leaves it literal. Same self-mapping trick as
    #     the usb device overlay, and for the same reason: no host probing, no readlink at bake.
    #   BARE/relative name -> bind the deployment's input FOLDER; only the folder is
    #     deployment-specific, so the config stays portable. Host side from CAM_INPUT_DIR (dev
    #     default ./input); container side is that same path when it's absolute (self-mapped
    #     again), else /input -- the mount point the README has always documented by hand.
    # Pure string work: whether the path EXISTS is a runtime fact on the target, never probed here.
    if stype in ("pcap", "replay"):
        ipath = str(src.get("path") or "").strip()
        if ipath.startswith("/"):
            # ALREADY COVERED? The data root is bind-mounted read-write by the base compose
            # (${RIG_DATA_DIR:-./recordings} -> ${RIG_DATA_DIR:-/data/recordings}), and the
            # documented replay shape (`replay.path: /data/recordings`) points straight into it.
            # Compose merges volumes BY TARGET, so a second, read-only bind on that same target
            # REPLACES the first -- which would both flip the recordings dir read-only (breaking a
            # replay that re-records) and swap its host side to a path that need not exist. Emit
            # nothing and let the existing mount serve it.
            droot = (os.environ.get("RIG_DATA_DIR") or "/data/recordings").strip().rstrip("/")
            # Rig replay input is an immutable subdirectory: mask just that input read-only,
            # including when the writable output data mount contains it.
            if ipath == droot or (ipath.startswith(droot + "/") and not os.environ.get("RIG_REPLAY_SOURCE")):
                pass
            else:
                # Self-pinned: no input ROOT is exported, because none is consulted -- an absolute
                # config path resolves to itself. Leaving CAM_INPUT_ROOT unset keeps the
                # container's CAM_INPUT_DIR empty rather than showing a "root" that is really a file.
                env["CAM_INPUT_SRC"] = env["CAM_INPUT_DST"] = ipath
        else:
            idir = (os.environ.get("CAM_INPUT_DIR") or "").strip().rstrip("/")
            env["CAM_INPUT_SRC"] = idir or "./input"
            env["CAM_INPUT_DST"] = env["CAM_INPUT_ROOT"] = idir if idir.startswith("/") else "/input"

    ros = by_name.get("ros2-bridge") or by_name.get("ros1-bridge")   # same topic/frame_id/encoding/debayer params
    if ros is not None:
        env["CAM_ROS_TOPIC"] = str(ros.get("topic", "image_raw"))
        env["CAM_FRAME_ID"] = str(ros.get("frame_id", name))
        # A: label a Bayer stream so image_proc can debayer it ('' = mono, derived from the header).
        env["CAM_ROS_ENCODING"] = ros_bayer_encoding(pixfmt)
        # B: optional in-bridge demosaic to rgb8.
        env["CAM_DEBAYER"] = "true" if ros.get("debayer", False) else "false"
        # Optional publish throttle (Hz; the bridge drops frames above it). Only emitted when set, so
        # an absent param keeps the bridge's own default (publish every frame).
        if ros.get("publish_rate") is not None:
            env["CAM_ROS_PUBLISH_RATE"] = str(ros.get("publish_rate"))

    # rmw_zenoh large-message knobs (ros2-bridge only -- ros1 has no zenoh). The launch file folds
    # these into ZENOH_CONFIG_OVERRIDE, layered on top of rmw_zenoh's defaults (deliberately NOT a
    # ZENOH_SESSION_CONFIG_URI, which would replace the whole default config). Raw zenoh paths and
    # RMW_ZENOH_* env knobs need no mapping here: set them as UPPERCASE params (passthrough below),
    # e.g. ZENOH_CONFIG_OVERRIDE or RMW_ZENOH_BUFFER_POOL_MAX_SIZE_BYTES.
    ros2 = by_name.get("ros2-bridge")
    if ros2 is not None:
        for param, key in (("zenoh_shm", "CAM_ZENOH_SHM"),
                           ("zenoh_shm_pool_size", "CAM_ZENOH_SHM_POOL_SIZE"),
                           ("zenoh_shm_msg_threshold", "CAM_ZENOH_SHM_MSG_THRESHOLD")):
            v = ros2.get(param)
            if v is not None:
                env[key] = ("true" if v else "false") if isinstance(v, bool) else str(v)
        # Keep docker's shm_size in lockstep with the zenoh pool: the pool is one POSIX segment in the
        # bridge container's /dev/shm, so a too-small tmpfs silently downgrades zenoh to the network
        # path. Under the stack's ipc:host model docker ignores shm_size (the HOST /dev/shm applies;
        # cam-up warns when that is too small) -- the derived value covers any non-host-IPC variant.
        # +64 MiB headroom (zenoh metadata segments; also docker's default floor). An explicit
        # UPPERCASE CAM_ROS2_SHM_SIZE param still wins (the passthrough loop runs last).
        pool = ros2.get("zenoh_shm_pool_size")
        if pool is not None:
            try:
                env["CAM_ROS2_SHM_SIZE"] = str(int(pool) + (64 << 20))
            except (TypeError, ValueError):
                sys.stderr.write(f"sensor_env: zenoh_shm_pool_size {pool!r} is not a byte count; "
                                 "not deriving CAM_ROS2_SHM_SIZE\n")

    # ros2-source: a ROS 2 image topic FEEDING this (camera.type: shm) instance. Everything but the
    # topic comes from the core's own `shm:` block, so the writer and the reader cannot disagree.
    rs = by_name.get("ros2-source")
    if rs is not None:
        shm = cfg.get("shm") or {}
        if stype != "shm":
            sys.stderr.write(f"sensor_env: ros2-source feeds a `camera.type: shm` instance; this config's "
                             f"camera.type is {stype!r} -- the core will not read what it writes\n")
        env["CAM_SOURCE_TOPIC"] = str(rs.get("topic", "image_raw"))
        env["CAM_SOURCE_TRANSPORT"] = str(shm.get("framing", "raw")).strip().lower()
        env["CAM_SOURCE_SOCKET"] = str(shm.get("socket_path", "/tmp/cam/in"))
        env["CAM_SOURCE_FORMAT"] = str(shm.get("pixel_format", "RGB"))
        env["CAM_SOURCE_WIDTH"] = str(shm.get("width", 640))
        env["CAM_SOURCE_HEIGHT"] = str(shm.get("height", 480))
        env["CAM_SOURCE_FPS"] = str(cam.get("frame_rate", 10))
        env["CAM_SOURCE_COMPRESSED"] = "true" if rs.get("compressed", False) else "false"
        env["CAM_SOURCE_QOS"] = str(rs.get("qos", "sensor"))

    web = by_name.get("webrtc-bridge")
    if web is not None:
        env["CAM_WIDTH"] = str(web.get("width", 512))
        env["CAM_HEIGHT"] = str(web.get("height", 512))
        env["CAM_FORMAT"] = str(web.get("format", "GRAY8"))
        env["CAM_FPS"] = str(web.get("fps", 25))
        env["CAM_SIGNALLING_PORT"] = str(web.get("port", 8443))
        # Discovery (docs/DISCOVERY.md): human-facing role label for the advertised descriptor; default
        # = the sensor name. (vehicle_id/producer_id/signalling default in the bridge from env/hostname.)
        env["CAM_STREAM_ROLE"] = str(web.get("role", name))
        # Bayer pattern from the camera pixel_format -> webrtc debayers the CFA preview to color
        # (bayer2rgb). '' = mono/raw passthrough. JP7/unixfd caps already carry it; JP6/raw-shm
        # run.sh applies it as video/x-bayer caps.
        env["CAM_BAYER"] = bayer_pattern(pixfmt)

    # Generic env passthrough: any UPPERCASE param key on an enabled plugin (e.g. CAM_WEBRTC_MAX_BITRATE,
    # VIDEO_CAPS, GST_PLUGIN_FEATURE_RANK) is emitted as an env var -- so ANY bridge env knob is
    # settable straight from the sensor YAML without teaching this file about it. Lowercase param keys keep
    # the friendly per-plugin mapping above. Runs last, so an explicit UPPERCASE key overrides a friendly
    # default. Keys must be well-formed env names and must not collide with the derived sensor identity
    # or the host environment (see _RESERVED_KEYS) -- config data must never steer cam-up itself.
    for params in by_name.values():
        for k, v in params.items():
            if not k.isupper():
                continue
            if not _ENV_KEY.match(k) or k in _RESERVED_KEYS or k.startswith(_RESERVED_PREFIXES):
                sys.stderr.write(f"sensor_env: ignoring param {k!r} (reserved or not a valid env name)\n")
                continue
            env[k] = str(v)

    # shell-quoted: cam-up eval-exports these lines, and values are config data -- a space must not
    # split a value and a metacharacter must never execute. (shlex.quote leaves simple tokens bare.)
    for k, v in env.items():
        print(f"{k}={shlex.quote(str(v))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
