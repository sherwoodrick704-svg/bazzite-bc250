#!/usr/bin/bash
IFACE=enp4s0
IDLE_MIN=15          # minutes idle before sleep
RATE_KBPS=1000       # below this outbound = "not streaming"
SAMPLE=5
TX=/sys/class/net/$IFACE/statistics/tx_bytes
idle=0
while true; do
  a=$(cat "$TX" 2>/dev/null); sleep "$SAMPLE"; b=$(cat "$TX" 2>/dev/null)
  kbps=$(( (b-a)*8 / 1000 / SAMPLE ))
  ssh=$(who 2>/dev/null | grep -c 'pts/')
  if [ "$kbps" -ge "$RATE_KBPS" ] || [ "$ssh" -gt 0 ]; then idle=0; else idle=$((idle+1)); fi
  if [ "$idle" -ge "$IDLE_MIN" ]; then
    logger -t bc250-autosleep "idle ${IDLE_MIN}m tx=${kbps}kbps ssh=${ssh} -> suspend"
    idle=0; systemctl suspend; sleep 40
  fi
  sleep 55
done
