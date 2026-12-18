#!/bin/bash
# Prepare a Raspberry Pi 5 with the AI HAT+ 2 (Hailo-10H) and a camera for the Hailo example. Run it from a copy
# of this repository, after sbc/install.sh:
#
#   sudo sbc/hailo/install.sh            on a running Pi (then reboot if it says so)
#   sbc/hailo/install.sh --no-apt        packages already installed (the image layer, which lists them)
#
# Installs, from Raspberry Pi OS:
#   - HailoRT for the Hailo-10H (h10-hailort, python3-h10-hailort) and its PCIe driver (h10-hailort-pcie-driver,
#     built with DKMS for the running kernel), held so that an upgrade cannot change them under a compiled model;
#   - hailo-models: precompiled models, including the general detector yolov8m_h10.hef;
#   - picamera2 and OpenCV for Python.
# Then makes /opt/rpi-aws-examples/hailo/venv (the OS's Python packages, plus the AWS IoT Device SDK), which the
# rpi-ex.HailoDetect component runs with, and writes /etc/rpi-aws-examples/component-groups (video, for the
# camera), so that rpi-aws-gg-setup adds the components' user to it, and a udev rule that gives /dev/dma_heap to
# video. Safe to run again.
set -euo pipefail

AWSIOTSDK_VERSION=1.31.0                 # as sbc/install.sh
HAILO_PACKAGES=(h10-hailort python3-h10-hailort h10-hailort-pcie-driver hailo-models)
OTHER_PACKAGES=(dkms build-essential python3-picamera2 python3-opencv python3-venv)
VENV=/opt/rpi-aws-examples/hailo/venv
GENERAL_MODEL=/usr/share/hailo-models/yolov8m_h10.hef
DIR=/etc/rpi-aws-examples

die() { echo "error: $*" >&2; exit 1; }
say() { echo "$*" >&2; }
apt=1
for arg in "$@"; do
  case "$arg" in
    --no-apt) apt=0 ;;
    *) echo "usage: install.sh [--no-apt]" >&2; exit 2 ;;
  esac
done
[ "$(id -u)" -eq 0 ] || die "run with sudo"
# In an image build (rpi-image-gen) systemd is not running: no hardware checks, no reboot advice.
running=0
[ -d /run/systemd/system ] && running=1

installed() { [ "$(dpkg-query -W -f='${db:Status-Abbrev}' "$1" 2>/dev/null)" = "ii " ]; }
# The Hailo-8 line (hailo-all, hailort) cannot be installed beside the Hailo-10H's.
for p in hailo-all hailort hailort-pcie-driver; do
  installed "$p" && die "$p (the Hailo-8 and 8L packages) is installed; this example is for the Hailo-10H. Remove it first"
done
if [ "$running" -eq 1 ] && ! grep -qs "Raspberry Pi 5" /proc/device-tree/model; then
  die "this is for a Raspberry Pi 5 (the AI HAT+ 2 fits only that); this is $(tr -d '\0' < /proc/device-tree/model)"
fi

driver_new=0
if [ "$apt" -eq 1 ]; then
  export DEBIAN_FRONTEND=noninteractive
  installed h10-hailort-pcie-driver || driver_new=1
  apt-get update -q >/dev/null
  # The driver builds against the running kernel's headers; the meta-package keeps them for later kernels.
  apt-get install -y -q "linux-headers-$(uname -r)" >/dev/null 2>&1 \
    || die "no headers for the running kernel $(uname -r). Update first: sudo apt full-upgrade -y && sudo reboot"
  apt-get install -y -q linux-headers-rpi-2712 "${OTHER_PACKAGES[@]}" "${HAILO_PACKAGES[@]}" >/dev/null
fi
apt-mark hold h10-hailort python3-h10-hailort h10-hailort-pcie-driver >/dev/null
[ -f "$GENERAL_MODEL" ] || die "$GENERAL_MODEL is missing: is hailo-models installed?"

# The components' Python: the OS's HailoRT, picamera2 and OpenCV, plus the Device SDK for IPC.
mkdir -p "$(dirname "$VENV")"
[ -x "$VENV/bin/python3" ] || python3 -m venv --system-site-packages "$VENV"
"$VENV/bin/pip" install -q --no-cache-dir "awsiotsdk==$AWSIOTSDK_VERSION"
"$VENV/bin/python3" -c "import hailo_platform, picamera2, cv2, awsiot" \
  || die "the environment in $VENV cannot import HailoRT, picamera2, OpenCV or the Device SDK"

# For rpi-aws-gg-setup. /dev/hailo0 needs no group: the driver's udev rule lets every user open it.
getent group rpi-ex >/dev/null || die "no group rpi-ex: run sbc/install.sh first"
install -d -m 750 -o root -g rpi-ex "$DIR"
echo video > "$DIR/component-groups"
chmod 644 "$DIR/component-groups"
# A core set up already: its components' user joins now.
for u in ggc_user gg_component; do
  id "$u" >/dev/null 2>&1 && usermod -aG video "$u"
done

# picamera2 allocates its buffers from /dev/dma_heap. Raspberry Pi OS gives the heaps to the video group with a
# rule in raspberrypi-sys-mods, which a minimal image (trixie-minbase) does not have; without it only root can
# use the camera. The same rule again does nothing on a full Raspberry Pi OS.
echo 'SUBSYSTEM=="dma_heap", GROUP="video", MODE="0660"' > /etc/udev/rules.d/60-rpi-aws-examples-dma-heap.rules
if [ "$running" -eq 1 ]; then
  udevadm control --reload && udevadm trigger --subsystem-match=dma_heap && udevadm settle
fi

if [ "$running" -eq 1 ]; then
  say "HailoRT $(dpkg-query -W -f='${Version}' h10-hailort); general model $GENERAL_MODEL"
  if [ "$driver_new" -eq 1 ] || ! [ -e /dev/hailo0 ]; then
    say "Reboot to load the Hailo driver (sudo reboot), then check with: hailortcli fw-control identify"
  else
    hailortcli fw-control identify >&2 || die "HailoRT cannot reach the Hailo-10H: is the AI HAT+ 2 fitted?"
  fi
fi
say "Installed. Next, on your computer: hailo-deploy (sbc/hailo/README.md)"
