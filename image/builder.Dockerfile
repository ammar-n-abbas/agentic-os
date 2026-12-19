# Tools to turn the root filesystem into a bootable UEFI disk, and to boot it in
# QEMU for testing. Everything that needs root happens as root *inside* this
# container, so building the OS needs no sudo on the host.
FROM debian:bookworm
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        e2fsprogs dosfstools mtools fdisk \
        grub-common grub-efi-amd64-bin \
        qemu-utils qemu-system-x86 ovmf python3 \
    && apt-get clean && rm -rf /var/lib/apt/lists/*
COPY assemble.sh qmp.py /usr/local/bin/
