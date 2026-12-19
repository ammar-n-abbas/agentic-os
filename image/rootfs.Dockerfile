# The Agentic OS root filesystem: Debian 12 + Linux kernel + systemd + Docker +
# Agentic OS. image/build.sh exports this container's filesystem into a bootable
# disk; the container itself is never run.
FROM debian:bookworm

ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
        linux-image-amd64 initramfs-tools \
        systemd systemd-sysv systemd-resolved systemd-timesyncd udev dbus \
        docker.io apparmor procps \
        python3 python3-venv \
        ca-certificates iproute2 iputils-ping curl less nano sudo util-linux kbd \
    && apt-get clean && rm -rf /var/lib/apt/lists/*

# Agentic OS, in its own virtualenv.
COPY pyproject.toml README.md /opt/agentic-os/src/
COPY agentic_os /opt/agentic-os/src/agentic_os
RUN python3 -m venv /opt/agentic-os/venv \
    && /opt/agentic-os/venv/bin/pip install --no-cache-dir /opt/agentic-os/src \
    && cp /opt/agentic-os/src/README.md /opt/agentic-os/README.md \
    && ln -s "$(/opt/agentic-os/venv/bin/python -c 'import claude_agent_sdk, os; print(os.path.dirname(claude_agent_sdk.__file__))')/_bundled/claude" /usr/local/bin/claude

# The one user. uid 1000 matches the uid the kernel's containers run as.
RUN useradd -m -u 1000 -s /bin/bash -G docker,sudo agent && passwd -l agent \
    && mkdir -p /var/lib/agentic-os

COPY image/files/ /
RUN chown -R agent:agent /home/agent \
    && systemctl enable agentd.service aos-prepare.service aos-announce.service docker.service \
        systemd-networkd.service systemd-resolved.service systemd-timesyncd.service \
    && systemctl set-default multi-user.target \
    && echo 'LANG=C.UTF-8' > /etc/default/locale \
    && printf 'LABEL=aos-root / ext4 errors=remount-ro 0 1\n' > /etc/fstab \
    && : > /etc/machine-id
