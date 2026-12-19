#!/bin/bash
# Runs inside the builder container. Reads the root filesystem as a tar stream on
# stdin and writes /out/agentic-os.img: a GPT disk with an EFI system partition
# (standalone GRUB) and an ext4 root partition. Sparse throughout.
set -euo pipefail

OUT=/out
WORK=$OUT/work
ROOT_MIB=${ROOT_MIB:-9216}
ESP_MIB=200
rm -rf "$WORK" && mkdir -p "$WORK/rootfs"
trap 'rm -rf "$WORK"' EXIT

echo "[1/5] unpacking the root filesystem"
tar -xpf - -C "$WORK/rootfs" --numeric-owner
cd "$WORK/rootfs"
rm -f .dockerenv
# Docker bind-mounts these during a build, so they arrive empty: write them now.
echo agentic-os > etc/hostname
printf '127.0.0.1 localhost\n127.0.1.1 agentic-os\n::1 localhost\n' > etc/hosts
ln -sf /run/systemd/resolve/stub-resolv.conf etc/resolv.conf
KVER=$(ls lib/modules | sort -V | tail -1)
test -f "boot/vmlinuz-$KVER" && test -f "boot/initrd.img-$KVER"
echo "      kernel $KVER, $(du -sh . | cut -f1) of files"

echo "[2/5] building the ext4 root partition (${ROOT_MIB} MiB)"
cd "$WORK"
mkfs.ext4 -q -L aos-root -d rootfs root.img "${ROOT_MIB}M"
rm -rf rootfs

echo "[3/5] building the EFI partition (GRUB)"
cat > grub.cfg <<EOF
set timeout=2
set default=0
search --no-floppy --label aos-root --set=root
menuentry "Agentic OS" {
    linux /boot/vmlinuz-$KVER root=LABEL=aos-root rw quiet console=ttyS0,115200 console=tty1
    initrd /boot/initrd.img-$KVER
}
EOF
grub-mkstandalone -O x86_64-efi -o BOOTX64.EFI \
    --modules="part_gpt ext2 search search_label linux normal echo gzio" \
    "boot/grub/grub.cfg=grub.cfg"
truncate -s ${ESP_MIB}M esp.img
mkfs.vfat -F 32 -n AOS-EFI esp.img >/dev/null
mmd -i esp.img ::/EFI ::/EFI/BOOT
mcopy -i esp.img BOOTX64.EFI ::/EFI/BOOT/BOOTX64.EFI

echo "[4/5] assembling the GPT disk"
DISK=$OUT/agentic-os.img
rm -f "$DISK"
truncate -s $((1 + ESP_MIB + ROOT_MIB + 1))M "$DISK"
sfdisk -q "$DISK" <<EOF
label: gpt
start=2048, size=${ESP_MIB}MiB, type=C12A7328-F81F-11D2-BA4B-00A0C93EC93B, name="EFI"
size=${ROOT_MIB}MiB, type=0FC63DAF-8483-4772-8E79-3D69D8477DE4, name="aos-root"
EOF
dd if=esp.img of="$DISK" bs=1M seek=1 conv=notrunc,sparse status=none
dd if=root.img of="$DISK" bs=1M seek=$((1 + ESP_MIB)) conv=notrunc,sparse status=none

echo "[5/5] done"
chown "${HOST_UID:-0}:${HOST_GID:-0}" "$DISK"
ls -lsh "$DISK"
