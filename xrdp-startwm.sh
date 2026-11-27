#!/bin/sh
# xrdp session start script (installed by xfce-auto): Xfce desktop with AT-SPI2 accessibility.
# Original kept as /etc/xrdp/startwm.sh.orig

if test -r /etc/profile; then
  . /etc/profile
fi
if test -r ~/.profile; then
  . ~/.profile
fi

# This host's /etc/environment points XDG paths at another account (runner); reset them.
UID_N=$(id -u)
unset XDG_CONFIG_HOME XDG_DATA_HOME XDG_CACHE_HOME XDG_STATE_HOME SESSION_MANAGER AT_SPI_BUS_ADDRESS
export XDG_CONFIG_HOME="$HOME/.config" XDG_DATA_HOME="$HOME/.local/share" \
       XDG_CACHE_HOME="$HOME/.cache" XDG_STATE_HOME="$HOME/.local/state" \
       XDG_CONFIG_DIRS="/etc/xdg" XDG_DATA_DIRS="/usr/local/share:/usr/share"
if [ -d "/run/user/$UID_N" ] && [ -O "/run/user/$UID_N" ]; then
  export XDG_RUNTIME_DIR="/run/user/$UID_N"
else
  export XDG_RUNTIME_DIR="/tmp/xdg-runtime-$(id -un)"; mkdir -p -m 700 "$XDG_RUNTIME_DIR"
fi
# Use the per-user systemd bus only if it belongs to this user's runtime dir
if [ -S "$XDG_RUNTIME_DIR/bus" ]; then
  export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
else
  unset DBUS_SESSION_BUS_ADDRESS
fi

export XDG_SESSION_TYPE=x11 XDG_CURRENT_DESKTOP=XFCE XDG_SESSION_DESKTOP=xfce DESKTOP_SESSION=xfce
export ACCESSIBILITY_ENABLED=1 GTK_MODULES=gail:atk-bridge GNOME_ACCESSIBILITY=1 \
       QT_ACCESSIBILITY=1 QT_LINUX_ACCESSIBILITY_ALWAYS_ON=1 NO_AT_BRIDGE=0

if [ -z "${DBUS_SESSION_BUS_ADDRESS:-}" ]; then
  exec dbus-launch --exit-with-session /bin/sh -c '
    gsettings set org.gnome.desktop.interface toolkit-accessibility true >/dev/null 2>&1
    exec startxfce4'
fi
gsettings set org.gnome.desktop.interface toolkit-accessibility true >/dev/null 2>&1 || true
exec startxfce4
