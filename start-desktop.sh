#!/usr/bin/env bash
# Persistent Xvfb + Xfce session on :1 (1920x1080) with AT-SPI2 accessibility enabled.
# Usage: start-desktop.sh [start|stop|status]
set -u
DISP=":1"
RES="1920x1080x24"
DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$DIR/logs"; mkdir -p "$LOG"
ENVF="$DIR/session.env"
ME="$(id -un)"; UID_N="$(id -u)"
export HOME="$(getent passwd "$ME" | cut -d: -f6)"

# Match by exact process name (comm, max 15 chars) so we never hit our own shell.
PROCS="Xvfb xfce4-session xfwm4 xfce4-panel xfdesktop xfsettingsd xfconfd Thunar xfce4-notifyd \
       at-spi-bus-laun at-spi2-registr gvfsd gvfsd-metadata dconf-service gpg-agent ssh-agent \
       xfce4-power-man polkit-gnome-au light-locker"

stop_session() {
  [ -f "$DIR/dbus.pid" ] && kill "$(cat "$DIR/dbus.pid")" 2>/dev/null
  for p in $PROCS; do pkill -u "$ME" -x "$p" 2>/dev/null; done
  # session dbus-daemons we started (never the systemd user bus)
  pgrep -u "$ME" -f '^/usr/bin/dbus-daemon (--syslog --fork|--config-file=/usr/share/defaults/at-spi2)' \
    | xargs -r kill 2>/dev/null
  sleep 1
  pgrep -u "$ME" -x Xvfb >/dev/null || rm -f /tmp/.X1-lock /tmp/.X11-unix/X1
  rm -f "$DIR/dbus.pid"
}

status() {
  xdpyinfo -display "$DISP" >/dev/null 2>&1 && pgrep -u "$ME" -x xfwm4 >/dev/null
}

case "${1:-start}" in
  stop)   stop_session; echo "stopped"; exit 0 ;;
  status) status && echo "running" || echo "not running"; exit 0 ;;
esac

if status; then echo "Session already running on $DISP"; exit 0; fi
stop_session

# --- Clean per-user environment: /etc/environment on this host points at another account ---
unset XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME XDG_STATE_HOME XDG_RUNTIME_DIR \
      DBUS_SESSION_BUS_ADDRESS SESSION_MANAGER XDG_SESSION_ID AT_SPI_BUS_ADDRESS
export XDG_CONFIG_HOME="$HOME/.config" XDG_DATA_HOME="$HOME/.local/share" \
       XDG_CACHE_HOME="$HOME/.cache" XDG_STATE_HOME="$HOME/.local/state" \
       XDG_CONFIG_DIRS="/etc/xdg" XDG_DATA_DIRS="/usr/local/share:/usr/share"
mkdir -p "$XDG_CONFIG_HOME" "$XDG_DATA_HOME" "$XDG_CACHE_HOME" "$XDG_STATE_HOME"
if [ -d "/run/user/$UID_N" ] && [ -O "/run/user/$UID_N" ]; then
  export XDG_RUNTIME_DIR="/run/user/$UID_N"
else
  export XDG_RUNTIME_DIR="/tmp/xdg-runtime-$ME"; mkdir -p -m 700 "$XDG_RUNTIME_DIR"
fi

export DISPLAY="$DISP"
export ACCESSIBILITY_ENABLED=1 GTK_MODULES=gail:atk-bridge GNOME_ACCESSIBILITY=1 \
       QT_ACCESSIBILITY=1 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 NO_AT_BRIDGE=0
export XDG_SESSION_TYPE=x11 XDG_CURRENT_DESKTOP=XFCE XDG_SESSION_DESKTOP=xfce

# --- X server ---
setsid nohup Xvfb "$DISP" -screen 0 "$RES" -ac +extension GLX +extension RANDR -nolisten tcp \
  >"$LOG/xvfb.log" 2>&1 </dev/null &
for i in $(seq 1 50); do xdpyinfo -display "$DISP" >/dev/null 2>&1 && break; sleep 0.2; done
xdpyinfo -display "$DISP" >/dev/null 2>&1 || { echo "Xvfb failed to start"; exit 1; }

# --- Dedicated session bus ---
eval "$(dbus-launch --sh-syntax </dev/null 2>>"$LOG/dbus.log")"
echo "$DBUS_SESSION_BUS_PID" > "$DIR/dbus.pid"

cat > "$ENVF" <<ENV
# Source this to talk to the :1 desktop (X11 + D-Bus + AT-SPI2)
export DISPLAY=$DISPLAY
export HOME=$HOME
export DBUS_SESSION_BUS_ADDRESS='$DBUS_SESSION_BUS_ADDRESS'
export XDG_RUNTIME_DIR=$XDG_RUNTIME_DIR
export XDG_CONFIG_HOME=$XDG_CONFIG_HOME XDG_DATA_HOME=$XDG_DATA_HOME XDG_CACHE_HOME=$XDG_CACHE_HOME XDG_STATE_HOME=$XDG_STATE_HOME
export ACCESSIBILITY_ENABLED=1 GTK_MODULES=gail:atk-bridge GNOME_ACCESSIBILITY=1 QT_ACCESSIBILITY=1 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 NO_AT_BRIDGE=0
export XDG_SESSION_TYPE=x11 XDG_CURRENT_DESKTOP=XFCE
ENV

# --- Accessibility: toolkit flag (GTK, Chromium/Chrome, Firefox) + AT-SPI2 bus/registry ---
gsettings set org.gnome.desktop.interface toolkit-accessibility true </dev/null >/dev/null 2>&1 || true
AT=$(ls /usr/libexec/at-spi-bus-launcher /usr/lib/at-spi2-core/at-spi-bus-launcher 2>/dev/null | head -1)
[ -n "$AT" ] && setsid nohup "$AT" --launch-immediately >"$LOG/atspi.log" 2>&1 </dev/null &
for i in $(seq 1 20); do
  timeout 2 dbus-send --session --print-reply --dest=org.a11y.Bus /org/a11y/bus org.a11y.Bus.GetAddress \
    </dev/null >/dev/null 2>&1 && break; sleep 0.3
done
timeout 3 dbus-send --session --print-reply --dest=org.a11y.Bus /org/a11y/bus org.freedesktop.DBus.Properties.Set \
  string:org.a11y.Status string:IsEnabled variant:boolean:true </dev/null >/dev/null 2>&1 || true

# --- Xfce ---
setsid nohup startxfce4 >"$LOG/xfce.log" 2>&1 </dev/null &
for i in $(seq 1 60); do pgrep -u "$ME" -x xfwm4 >/dev/null && break; sleep 0.5; done
if pgrep -u "$ME" -x xfwm4 >/dev/null; then
  # Deterministic layout for benchmarking: no auto-hiding panels
  for _ in $(seq 1 20); do pgrep -u "$ME" -x xfce4-panel >/dev/null && break; sleep 0.5; done
  sleep 2
  for p in $(xfconf-query -c xfce4-panel -p /panels 2>/dev/null | grep -oE '[0-9]+'); do
    xfconf-query -c xfce4-panel -p "/panels/panel-$p/autohide-behavior" -n -t uint -s 0 </dev/null 2>/dev/null
  done
  xfce4-panel -r >/dev/null 2>&1 </dev/null &
  sleep 2
  echo "Xfce started on $DISPLAY (env saved to $ENVF)"
else
  echo "WARNING: xfwm4 not detected; see $LOG/xfce.log"; exit 2
fi
