#!/usr/bin/bash
set -u
U=bazzite
H="$(getent passwd "$U" | cut -d: -f6)"
[ -n "$H" ] || exit 0
SKEL=/usr/share/bc250/skel
install -d -o "$U" -g "$U" "$H/.config/sunshine" "$H/.config/systemd/user" \
  "$H/.config/systemd/user/graphical-session.target.wants"
while IFS= read -r rel; do
  src="$SKEL/$rel"; dst="$H/$rel"
  [ -e "$src" ] || continue
  [ -e "$dst" ] && continue
  install -D -o "$U" -g "$U" -m 0644 "$src" "$dst"
done <<REL
.config/sunshine/sunshine.conf
.config/systemd/user/sunshine.service
.config/systemd/user/sunshine-kick.service
REL
cd "$H/.config/systemd/user/graphical-session.target.wants" || exit 0
for u in sunshine.service sunshine-kick.service; do
  [ -e "$u" ] || ln -sf "../$u" "$u"
done
chown -R "$U:$U" "$H/.config/systemd" "$H/.config/sunshine"
exit 0
