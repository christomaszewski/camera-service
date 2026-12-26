#!/bin/bash
# Source the ROS 1 distro + this workspace's overlay, then exec the command.
set -e
source "/opt/ros/${ROS_DISTRO}/setup.bash"
source /ws/install/setup.bash

# Wait (30 s at most, then start anyway) for the core to serve its transport socket: a bridge that finds
# nobody there exits, and starting ROS over and over costs a booting vehicle more than waiting here.
# ROS 1 reads the shm + 36-byte header endpoint (/tmp/cam/frames).
sock="${CAM_TRANSPORT_SOCKET:-${CAM_SHM_SOCKET:-/tmp/cam/frames}}"
exec python3 /wait_for_core.py "$sock" 30 "$@"
