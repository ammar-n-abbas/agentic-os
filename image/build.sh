#!/bin/bash
# Build the bootable Agentic OS disk image: build/agentic-os.img
#
#   image/build.sh            build the image (needs Docker, no sudo)
#   image/build.sh --discard-vm   rebuild even though the test VM has saved changes
#   image/vm.sh start|shot|stop   boot it in QEMU (KVM) for testing
#
# To run it on a real PC: write build/agentic-os.img to a USB stick (16 GB+), e.g.
#   sudo dd if=build/agentic-os.img of=/dev/sdX bs=4M conv=fsync status=progress
# and boot it with UEFI. GRUB isn't signed, so turn Secure Boot off.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p build
# The test VM keeps its changes (sign-in, goals) in an overlay on top of the image.
# A new image under an old overlay corrupts it, so stop and say so.
if [ -f build/vm-overlay.qcow2 ] && [ "${1:-}" != "--discard-vm" ]; then
    echo "build/vm-overlay.qcow2 holds the test VM's changes (Claude sign-in, goals)."
    echo "A new image can't keep them. To rebuild and start the VM fresh:"
    echo "  image/vm.sh reset && image/build.sh --discard-vm"
    exit 1
fi

echo "== building the root filesystem (Debian + kernel + Docker + Agentic OS)"
docker build -q -f image/rootfs.Dockerfile -t aos-rootfs:latest . >/dev/null
echo "== building the disk tools"
docker build -q -f image/builder.Dockerfile -t aos-builder:latest image >/dev/null

echo "== assembling the disk"
cid=$(docker create aos-rootfs:latest /bin/true)
trap 'docker rm -f "$cid" >/dev/null' EXIT
# Stream the filesystem straight into the builder: no tarball on disk.
docker export "$cid" | docker run --rm -i -v "$PWD/build:/out" \
    -e HOST_UID="$(id -u)" -e HOST_GID="$(id -g)" aos-builder:latest assemble.sh

echo "== build/agentic-os.img is ready. Try it: image/vm.sh start"
