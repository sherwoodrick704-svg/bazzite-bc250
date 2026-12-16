# Personal BC250 image: stock Bazzite (daily updates) + BC250 bits baked in.
# Base = the exact stock image you started on. Swap the tag if you ever change desktop.
FROM ghcr.io/ublue-os/bazzite-deck-gnome:stable-45.20261207

# Copy build script and run it.
# (Old bases needed `ostree container commit`; current bootc bases reject it, so we lint instead.)
COPY system_files /
COPY build_files /tmp/build_files
RUN chmod +x /tmp/build_files/build.sh \
 && /tmp/build_files/build.sh \
 && (bootc container lint || echo "WARN: bootc lint reported issues (non-fatal)")
