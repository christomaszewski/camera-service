#!/usr/bin/env bash
# Build the camera-service images and push them to a registry, so a fleet of Jetsons can PULL them
# instead of building per-vehicle. Jetsons are arm64, so run this on an arm64 host (an Orin is
# perfect) for a native build, or cross-build from x86 with PLATFORM_FLAG (slow; needs qemu binfmt).
#
# The `dev` variant is the same mechanism pointed at a non-Jetson arm64/amd64 box (a bench machine, an
# arm64 Mac, CI): it builds cam-dev (core-driver/Dockerfile.dev -- GStreamer 1.28.10, no NVIDIA
# stack) instead of cam-core, so a bench box PULLS the same image the vehicles' tag matrix was cut
# from instead of rebuilding it locally. Dev uses Ubuntu 26.04, unixfd transport and the same
# pinned GStreamer build in the core and WebRTC bridge.
#
#   tools/build-images.sh [registry[:port]] [tag]
#     registry   your local registry, e.g. registry.lan:5000. Falls back to $RIG_IMAGE_REGISTRY (the
#                fleet registry rig injects), so rig's build phase sets ONE var for build + deploy.
#     tag        pushed EXACTLY as given: a bare platform (jp7 -- the legacy shape, and the default)
#                or a composed <version>-<platform> (v1.4.0-jp7 -- the fleet matrix shape; rig invokes
#                once per platform in `build.platforms`). The jp6/jp7/dev BUILD VARIANT (base image,
#                image set) comes from $RIG_TARGET_PLATFORM when set, else is derived from the tag
#                (bare platform or its -jp6/-jp7/-dev suffix).
#
#   env knobs:
#     IMAGES="cam-core ros2-bridge webrtc-bridge"   subset to build (default: all three)
#     BASE_IMAGE=...                 core base; defaults from the tag (jp6 -> l4t-base, dev -> ubuntu:26.04,
#                                    else ubuntu:24.04). Feeds cam-core's BASE_IMAGE arg, or cam-dev's BASE.
#     CAM_DEV_TARGET=distro          build the distro-only core for compatibility (dev: modern default)
#     CAM_WEBRTC_TARGET=runtime      build the distro-only bridge (dev: modern default)
#     ROS_DISTRO=lyrical             ros2-bridge ROS 2 distro
#     RIG_BASE_IMAGE=...             resolved fleet ROS base, passed verbatim to ros2-bridge ONLY
#                                    (both build stages); empty/unset keeps the stock ROS parent.
#     RIG_ROS_RMW=rmw_zenoh_cpp      fleet middleware package to install in ros2-bridge; falls back
#                                    to CAM_ROS_RMW, then Zenoh. Runtime RMW_IMPLEMENTATION is separate.
#     PUSH=1                         set 0 to build+tag locally without pushing
#     PLATFORM_FLAG=                 e.g. --platform=linux/arm64 to cross-build from x86
#     RIG_BUILD_NO_CACHE=1           rig's build-env contract: `rig build --no-cache` exports this;
#                                    adds --no-cache AND --pull to every docker build, so a
#                                    deliberate refresh also re-pulls the shared parents (notably
#                                    ros:<distro>-ros-base) instead of inheriting a stale local copy
#
#   examples:
#     tools/build-images.sh registry.lan:5000                      # all three -> :jp7 (ubuntu:24.04), pushed
#     IMAGES="cam-core ros2-bridge" tools/build-images.sh registry.lan:5000
#     PUSH=0 tools/build-images.sh registry.lan:5000               # local build only
#     tools/build-images.sh registry.lan:5000 jp6                  # JP6 -> auto slim l4t-base, tag jp6
#     tools/build-images.sh registry.lan:5000 v1.4.0-jp6           # fleet matrix tag (variant from suffix)
#     RIG_TARGET_PLATFORM=jp6 tools/build-images.sh reg v1.4.0-jp6 # what `rig build` invokes per platform
#     PUSH=0 IMAGES=cam-dev tools/build-images.sh reg dev          # local bench image, no push
#     tools/build-images.sh registry.lan:5000 v1.4.0-dev           # bench image on the fleet matrix tag
set -euo pipefail
REPO="$(cd "$(dirname "$0")/.." && pwd)"
cd "$REPO"
. "$REPO/tools/rig-build.sh"

# Registry from $1, else rig's RIG_IMAGE_REGISTRY (one var for build + deploy). PUSH=0 skips the push.
REGISTRY="${1:-${RIG_IMAGE_REGISTRY:-}}"
: "${REGISTRY:?usage: build-images.sh [registry[:port]] [tag], or set RIG_IMAGE_REGISTRY  (e.g. registry.lan:5000 jp7)}"
TAG="${2:-${RIG_TARGET_PLATFORM:-jp7}}"
# Build VARIANT (jp6 | jp7 | dev) selects the core base + the default image set: jp6 -> slim l4t-base +
# the Noetic ros1-bridge (ROS 1 is jp6-class); jp7 -> ubuntu:24.04, no ros1-bridge; dev -> cam-dev on
# ubuntu:26.04 + GStreamer 1.28.10 for a non-Jetson arm64/amd64 bench box. RIG_TARGET_PLATFORM
# (rig's standard per-target platform var) wins; else derive from the tag -- a bare platform (legacy)
# or a composed <version>-<platform> suffix. The TAG is pushed verbatim either way. Override
# BASE_IMAGE / IMAGES individually as before.
VARIANT=""
case "${RIG_TARGET_PLATFORM:-}" in
  jp6|jp7|dev|jp6m) VARIANT="$RIG_TARGET_PLATFORM" ;;
  "") ;;
  *) echo "build-images: RIG_TARGET_PLATFORM='${RIG_TARGET_PLATFORM}' is not jp6|jp7|dev; deriving the variant from the tag" >&2 ;;
esac
if [ -z "$VARIANT" ]; then
  case "$TAG" in
    jp6m|*-jp6m) VARIANT=jp6m ;;
    jp6|*-jp6) VARIANT=jp6 ;;
    dev|*-dev) VARIANT=dev ;;
    *)         VARIANT=jp7 ;;
  esac
fi
DEV_TARGET="${CAM_DEV_TARGET:-distro}"
WEBRTC_TARGET="${CAM_WEBRTC_TARGET:-runtime}"
case "$VARIANT" in
  # JP6: the host's nvidia runtime injects the multimedia + nv plugin layer (drivers.csv) into a
  # container that asks (NVIDIA_VISIBLE_DEVICES -- the images set it). L4T_MULTIMEDIA=r36.4 bakes the
  # layer from NVIDIA's apt repo instead, for a host whose CSV lacks it (opt-in; version-mixing risk).
  jp6) BASE_IMAGE="${BASE_IMAGE:-nvcr.io/nvidia/l4t-base:r36.2.0}"
       IMAGES="${IMAGES:-cam-core ros2-bridge ros1-bridge webrtc-bridge}" ;;
  # Dev core and WebRTC use the same pinned GStreamer; ROS keeps its distro packages.
  dev) BASE_IMAGE="${BASE_IMAGE:-${CAM_DEV_BASE:-ubuntu:26.04}}"
       WEBRTC_BASE="${WEBRTC_BASE:-${CAM_WEBRTC_BASE:-ubuntu:26.04}}"
       GST_RS_TAG="${GST_RS_TAG:-${CAM_GST_RS_TAG:-gstreamer-1.28.10}}"
       DEV_TARGET="${CAM_DEV_TARGET:-modern}"
       WEBRTC_TARGET="${CAM_WEBRTC_TARGET:-modern}"
       IMAGES="${IMAGES:-cam-dev ros2-bridge webrtc-bridge}" ;;
  # jp6m (EXPERIMENT, docs/jp6-modern-userspace.md): a JP6 host running a 26.04 userspace -- GStreamer
  # 1.28 + gst-plugins-rs 0.15 -- with the L4T stack injected by the host's nvidia runtime / CDI.
  # cam-dev rides along (apt-packaged Aravis 0.8.34 on 26.04): the bench row of the experiment.
  jp6m) BASE_IMAGE="${BASE_IMAGE:-ubuntu:26.04}"
        WEBRTC_BASE="${WEBRTC_BASE:-ubuntu:26.04}"
        GST_RS_TAG="${GST_RS_TAG:-gstreamer-1.28.10}"
        IMAGES="${IMAGES:-cam-core ros2-bridge webrtc-bridge}" ;;   # cam-dev:jp6m (the bench row) on request: IMAGES=cam-dev
  *)   BASE_IMAGE="${BASE_IMAGE:-ubuntu:24.04}"
       IMAGES="${IMAGES:-cam-core ros2-bridge webrtc-bridge}" ;;
esac
ROS_DISTRO="${ROS_DISTRO:-lyrical}"
ROS_RMW="${RIG_ROS_RMW:-${CAM_ROS_RMW:-rmw_zenoh_cpp}}"
L4T_MULTIMEDIA="${L4T_MULTIMEDIA:-}"
L4T_VERSION="${L4T_VERSION:-}"
PUSH="${PUSH:-1}"
PLATFORM_FLAG="${PLATFORM_FLAG:-}"
if [ -n "${RIG_BUILD_PLATFORMS:-}" ]; then PLATFORM_FLAG=""; fi

REFS=()
build_one() {                      # build_one <image-name> <dockerfile> [extra docker build args...]
  local name="$1" dockerfile="$2"; shift 2
  local ref="$REGISTRY/$name:$TAG"
  echo "==> building $ref" >&2
  # ${RIG_BUILD_NO_CACHE:+...}: rig's build-env contract -- `rig build --no-cache` exports
  # RIG_BUILD_NO_CACHE=1 and scripts opt in. --pull rides along because a deliberate refresh must
  # re-pull the shared ros:<distro>-ros-base parent too, or "fresh" builds keep inheriting the
  # stale local copy. Unquoted on purpose: each expands to one word or none (safe under set -u).
  rig_build "$ref" ${PLATFORM_FLAG:+$PLATFORM_FLAG} \
    -f "$dockerfile" "$@" .   # context = repo root
  REFS+=("$ref")
}

for img in $IMAGES; do
  case "$img" in
    cam-core)     build_one cam-core     core-driver/Dockerfile           --build-arg "BASE_IMAGE=$BASE_IMAGE" \
                     --build-arg "L4T_MULTIMEDIA=$L4T_MULTIMEDIA" --build-arg "L4T_VERSION=$L4T_VERSION" ;;
    cam-dev)      build_one cam-dev      core-driver/Dockerfile.dev       --target "$DEV_TARGET" --build-arg "BASE=$BASE_IMAGE" ;;   # NB: the dev image's arg is BASE, not BASE_IMAGE
    ros2-bridge)   build_one ros2-bridge   plugins/ros2-bridge/Dockerfile   --build-arg "ROS_DISTRO=$ROS_DISTRO" \
                     --build-arg "ROS_RMW=$ROS_RMW" \
                     ${RIG_BASE_IMAGE:+--build-arg "BASE_IMAGE=$RIG_BASE_IMAGE"} ;;
    ros1-bridge)   build_one ros1-bridge   plugins/ros1-bridge/Dockerfile ;;   # Noetic (ROS_DISTRO baked in)
    webrtc-bridge) build_one webrtc-bridge plugins/webrtc-bridge/Dockerfile --target "$WEBRTC_TARGET" \
                     ${WEBRTC_BASE:+--build-arg "BASE_IMAGE=$WEBRTC_BASE"} ${GST_RS_TAG:+--build-arg "GST_RS_TAG=$GST_RS_TAG"} \
                     --build-arg "L4T_MULTIMEDIA=$L4T_MULTIMEDIA" --build-arg "L4T_VERSION=$L4T_VERSION" ;;
    *) echo "build-images: unknown image '$img' (want: cam-core|cam-dev|ros2-bridge|ros1-bridge|webrtc-bridge)" >&2; exit 1 ;;
  esac
done

echo
echo "built$([ "$PUSH" = 1 ] && echo ' + pushed') ${#REFS[@]} image(s):"
printf '  %s\n' "${REFS[@]}"
echo
case "$VARIANT" in
  dev) echo "On an arm64/amd64 bench box (no Jetson; after cloning the repo there):"
       echo "  export CAM_REGISTRY=$REGISTRY"
       echo "  ./cam-up --dev config/sensors/<sensor>.yaml pull"
       echo "  ./cam-up --dev config/sensors/<sensor>.yaml up -d" ;;
  jp6m) echo "On a JP6 vehicle provisioned for the modern userspace (rig provision --platform jp6m):"
        echo "  export CAM_REGISTRY=$REGISTRY"
        echo "  ./cam-up --jp6m config/sensors/<sensor>.yaml pull"
        echo "  ./cam-up --jp6m config/sensors/<sensor>.yaml up -d" ;;
  *)   echo "On a JP$([ "$VARIANT" = jp6 ] && echo 6 || echo 7) vehicle (after cloning the repo there):"
       echo "  export CAM_REGISTRY=$REGISTRY"
       echo "  ./cam-up config/sensors/<sensor>.yaml pull"
       echo "  ./cam-up config/sensors/<sensor>.yaml up -d" ;;
esac
