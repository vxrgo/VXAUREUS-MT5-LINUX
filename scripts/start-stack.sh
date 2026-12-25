#!/usr/bin/env bash
# Headless MetaTrader 5 (Wine) + Xvfb + x11vnc + noVNC launcher
set -uo pipefail

export DISPLAY="${DISPLAY:-:99}"
export WINEPREFIX="${WINEPREFIX:-/opt/mt5/prefix}"
export WINEDEBUG="${WINEDEBUG:--all}"

VNC_PORT="${VNC_PORT:-5900}"
NOVNC_PORT="${NOVNC_PORT:-6080}"
VNC_PASSWORD="${VNC_PASSWORD:-}"
DISPLAY_NUM="${DISPLAY#:}"

if [ -z "$VNC_PASSWORD" ]; then
    echo "ERROR: VNC_PASSWORD is not set. Configure it in /etc/mt5-stack/mt5.env" >&2
    exit 1
fi

# Clean up any leftover processes or stale X lock files
pkill -9 -f "[t]erminal64" 2>/dev/null || true
pkill -9 -f "[M]etaEditor64" 2>/dev/null || true
WINEPREFIX="$WINEPREFIX" /usr/bin/wineserver -k 2>/dev/null || true
pkill -9 -f "Xvfb ${DISPLAY}" 2>/dev/null || true
pkill -9 x11vnc 2>/dev/null || true
pkill -9 -f websockify 2>/dev/null || true
rm -f "/tmp/.X${DISPLAY_NUM}-lock" "/tmp/.X11-unix/X${DISPLAY_NUM}" 2>/dev/null || true
sleep 1

# Start virtual framebuffer
Xvfb "$DISPLAY" -screen 0 1280x800x24 -nolisten tcp &
sleep 2

# Start localhost-only VNC and noVNC (access securely via SSH port forwarding)
x11vnc -localhost -rfbport "$VNC_PORT" -display "$DISPLAY" -passwd "$VNC_PASSWORD" -forever -shared -quiet -bg
websockify --web=/usr/share/novnc "127.0.0.1:${NOVNC_PORT}" "127.0.0.1:${VNC_PORT}" &

# Dismiss startup modal popups (e.g. "Open an account") and enable Algo Trading (Ctrl+E)
(
    for _ in {1..5}; do
        sleep 2
        DISPLAY="$DISPLAY" xdotool key Escape 2>/dev/null || true
    done
    sleep 3
    for w in $(DISPLAY="$DISPLAY" xdotool search --onlyvisible "" 2>/dev/null || true); do
        DISPLAY="$DISPLAY" xdotool key --window "$w" ctrl+e 2>/dev/null || true
    done
) &

cd "${WINEPREFIX}/drive_c/Program Files/MetaTrader 5"
exec /usr/bin/wine terminal64.exe
