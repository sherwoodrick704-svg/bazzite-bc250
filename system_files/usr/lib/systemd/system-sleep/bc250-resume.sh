#!/usr/bin/bash
case "$1/$2" in
  post/*)
    ethtool -s enp4s0 wol g 2>/dev/null
    echo enabled > /sys/class/net/enp4s0/device/power/wakeup 2>/dev/null
    sleep 3
    BUID=$(id -u bazzite)
    sudo -u bazzite DISPLAY=:0 xprop -root -f GAMESCOPE_COMPOSITE_FORCE 32c -set GAMESCOPE_COMPOSITE_FORCE 1 2>/dev/null
    sudo -u bazzite XDG_RUNTIME_DIR=/run/user/$BUID systemctl --user restart sunshine 2>/dev/null
    sudo -u bazzite XDG_RUNTIME_DIR=/run/user/$BUID WAYLAND_DISPLAY=gamescope-0 gamescopectl debug_set_fps_limit 30 2>/dev/null
    ;;
esac
