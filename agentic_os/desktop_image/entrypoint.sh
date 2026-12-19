#!/bin/bash
# Start the virtual display, the desktop, and the noVNC viewer.
set -e
W=${SCREEN_WIDTH:-1280}
H=${SCREEN_HEIGHT:-800}

Xvfb :1 -screen 0 "${W}x${H}x24" -nolisten tcp &
for i in $(seq 1 50); do xdotool getdisplaygeometry >/dev/null 2>&1 && break; sleep 0.1; done

dbus-launch --exit-with-session startxfce4 >/tmp/xfce.log 2>&1 &

# VNC listens only inside the container; noVNC (websockify) is the only way in,
# and the host publishes it on 127.0.0.1 only.
x11vnc -display :1 -forever -shared -nopw -localhost -rfbport 5900 -quiet >/tmp/vnc.log 2>&1 &
exec websockify --web /usr/share/novnc 6080 localhost:5900 >/tmp/novnc.log 2>&1
