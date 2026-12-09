#!/usr/bin/bash
IFACE=enp4s0
IDLE_MIN=15          # minutes idle before sleep
NET_KBPS=1000        # below this combined net (tx+rx) = "no stream/download"
DISK_KBPS=80000      # below this disk I/O (nvme+usb) = "no copy/update" (~10 MB/s)
SAMPLE=5

net_bytes() {   # tx + rx on IFACE
  local t r
  t=$(cat /sys/class/net/$IFACE/statistics/tx_bytes 2>/dev/null || echo 0)
  r=$(cat /sys/class/net/$IFACE/statistics/rx_bytes 2>/dev/null || echo 0)
  echo $(( t + r ))
}
disk_bytes() {  # read + write bytes across nvme0n1 and any USB disks (sd*)
  local total=0 dev sr sw rest
  for dev in nvme0n1 sd[a-z]; do
    [ -e /sys/block/$dev/stat ] || continue
    read -r _ _ sr _ _ _ sw rest < /sys/block/$dev/stat
    total=$(( total + (sr + sw) * 512 ))
  done
  echo "$total"
}
updating() {    # image / system / flatpak transaction in progress
  pgrep -x 'rpm-ostree|bootc|uupd|ublue-update|skopeo|ostree' >/dev/null 2>&1
}

idle=0
while true; do
  na=$(net_bytes); da=$(disk_bytes); sleep "$SAMPLE"; nb=$(net_bytes); db=$(disk_bytes)
  nkbps=$(( (nb-na)*8 / 1000 / SAMPLE )); [ "$nkbps" -lt 0 ] && nkbps=0
  dkbps=$(( (db-da)*8 / 1000 / SAMPLE )); [ "$dkbps" -lt 0 ] && dkbps=0
  ssh=$(who 2>/dev/null | grep -c 'pts/')
  if [ "$nkbps" -ge "$NET_KBPS" ] || [ "$dkbps" -ge "$DISK_KBPS" ] || [ "$ssh" -gt 0 ] || updating; then
    idle=0
  else
    idle=$((idle+1))
  fi
  if [ "$idle" -ge "$IDLE_MIN" ]; then
    logger -t bc250-autosleep "idle ${IDLE_MIN}m net=${nkbps}kbps disk=${dkbps}kbps ssh=${ssh} -> suspend"
    idle=0; systemctl suspend; sleep 40
  fi
  sleep 55
done
