#!/bin/bash
H=$(for h in /sys/class/hwmon/hwmon*; do [ -e "$h/pwm2" ] && [ -e "$h/fan2_input" ] && echo "$h" && break; done)
K=$(for h in /sys/class/hwmon/hwmon*; do [ "$(cat "$h/name" 2>/dev/null)" = "k10temp" ] && echo "$h" && break; done)
[ -z "$K" ] && K="$H"
echo 1 > "$H/pwm2_enable" 2>/dev/null
while true; do
  t=$(( $(cat "$K/temp1_input" 2>/dev/null || echo 0) / 1000 ))
  if   [ "$t" -ge 80 ]; then p=255
  elif [ "$t" -ge 72 ]; then p=210
  elif [ "$t" -ge 64 ]; then p=170
  elif [ "$t" -ge 56 ]; then p=130
  elif [ "$t" -ge 48 ]; then p=100
  else p=85; fi
  echo "$p" > "$H/pwm2" 2>/dev/null
  sleep 3
done
