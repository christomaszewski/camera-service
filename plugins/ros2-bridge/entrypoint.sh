#!/bin/bash
# Source the ROS distro + this package's overlay, then exec the command.
set -e
source "/opt/ros/${ROS_DISTRO}/setup.bash"
source /ws/install/setup.bash

# Wait (30 s at most, then start anyway) for the core to serve its transport socket: a bridge that finds
# nobody there exits, and starting ROS over and over costs a booting vehicle more than waiting here.
# The socket differs by transport: unixfd (JP7) -> /tmp/cam/unixfd, shm+header (JP6) -> /tmp/cam/frames;
# mirror the same selection the launch file makes from CAM_PLATFORM/TRANSPORT.
# ros2-source OWNS its socket (the core is its client): nothing to wait for -- its compose sets CAM_WAIT_SOCKET=0.
if [ "${CAM_WAIT_SOCKET:-1}" = 0 ]; then exec "$@"; fi
transport="${CAM_TRANSPORT:-}"
[ "$transport" = shm ] && transport=header
if [ "$transport" != unixfd ] && [ "$transport" != header ]; then
  case "${CAM_PLATFORM:-}" in jp7|jp6m|dev) transport=unixfd;; *) transport=header;; esac
fi
default_sock="/tmp/cam/frames"; [ "$transport" = unixfd ] && default_sock="/tmp/cam/unixfd"
sock="${CAM_TRANSPORT_SOCKET:-${CAM_SHM_SOCKET:-$default_sock}}"
exec python3 /wait_for_core.py "$sock" 30 "$@"
