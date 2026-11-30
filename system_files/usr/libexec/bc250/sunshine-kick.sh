#!/usr/bin/bash
for i in $(seq 1 120); do
  compgen -G "$XDG_RUNTIME_DIR/gamescope-*" >/dev/null 2>&1 && break
  sleep 1
done
for i in $(seq 1 120); do
  pgrep -x steamwebhelper >/dev/null 2>&1 && break
  sleep 1
done
sleep 8
# Force gamescope to composite so Sunshine's KMS grab sees the real frame
# (fixes black stream from gamescope direct-scanout overlay planes; Sunshine #5839)
DISPLAY=:0 xprop -root -f GAMESCOPE_COMPOSITE_FORCE 32c -set GAMESCOPE_COMPOSITE_FORCE 1 2>/dev/null
systemctl --user restart sunshine
