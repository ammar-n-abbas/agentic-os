#!/bin/bash
# Boot build/agentic-os.img in QEMU with KVM, inside the builder container (so the
# host needs no QEMU install and no sudo). The base image is never modified: the
# VM writes to build/vm-overlay.qcow2.
#
#   image/vm.sh start    boot (dashboard: http://127.0.0.1:7979, VNC: 127.0.0.1:5905)
#   image/vm.sh shot F   save a screenshot of the VM's screen to build/F.png
#   image/vm.sh key K    press keys, e.g. ctrl-alt-f2      image/vm.sh type "text"
#   image/vm.sh url      print the dashboard link, token included (waits for boot)
#   image/vm.sh stop     shut down; image/vm.sh reset  also discard the VM's changes
set -euo pipefail
cd "$(dirname "$0")/.."
NAME=aos-vm
case "${1:-}" in
start)
    docker rm -f $NAME >/dev/null 2>&1 || true
    # Host networking: QEMU's user-mode network only answers forwarded connections
    # that arrive on loopback, so bind the forwards directly on the host's 127.0.0.1.
    docker run -d --name $NAME --network host --device /dev/kvm -v "$PWD/build:/out" \
        aos-builder:latest sh -c '
        rm -f /out/serial.log  # so "url" never finds the previous boot'"'"'s link
        [ -f /out/vm-overlay.qcow2 ] || qemu-img create -q -f qcow2 -F raw \
            -b /out/agentic-os.img /out/vm-overlay.qcow2
        exec qemu-system-x86_64 -enable-kvm -cpu host -m 6G -smp 4 \
            -bios /usr/share/ovmf/OVMF.fd \
            -drive file=/out/vm-overlay.qcow2,if=virtio \
            -nic user,model=virtio-net-pci,hostfwd=tcp:127.0.0.1:7979-:7878 \
            -vga std -display vnc=127.0.0.1:5 \
            -serial file:/out/serial.log -qmp unix:/out/qmp.sock,server,nowait' >/dev/null
    echo "booting. VNC viewer: 127.0.0.1:5905. Dashboard link: image/vm.sh url"
    ;;
url)
    for _ in $(seq 180); do
        line=$(grep -a -o 'AOS-DASHBOARD [^[:space:]]*' build/serial.log 2>/dev/null | tail -1 || true)
        [ -n "$line" ] && { echo "${line#AOS-DASHBOARD }"; exit 0; }
        sleep 1
    done
    echo "no link yet: is the VM running (image/vm.sh start)?" >&2; exit 1 ;;
shot) docker exec $NAME qmp.py screendump "/out/${2:-screen}.png" >/dev/null
      docker exec $NAME chown "$(id -u):$(id -g)" "/out/${2:-screen}.png"
      echo "build/${2:-screen}.png" ;;
key)  docker exec $NAME qmp.py sendkey "$2" >/dev/null ;;
type) docker exec $NAME qmp.py type "$2" >/dev/null ;;
stop|reset)
    docker exec $NAME qmp.py quit >/dev/null 2>&1 || true
    sleep 1
    docker run --rm -v "$PWD/build:/out" aos-builder:latest sh -c \
        "chown -R $(id -u):$(id -g) /out; rm -f /out/qmp.sock $([ "$1" = reset ] && echo /out/vm-overlay.qcow2)"
    docker rm -f $NAME >/dev/null 2>&1 || true
    echo "stopped" ;;
*) sed -n '2,12p' "$0"; exit 1 ;;
esac
