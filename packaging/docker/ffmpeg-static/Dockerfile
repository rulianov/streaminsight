# Scratch image holding the pinned static ffmpeg/ffprobe (n9.0.2-39-g7adfbe40dc-20261030, GPL v3, libvmaf/libsrt/librist),
# the same build the native install runs. Pushed once to ECR as streaminsight/ffmpeg-static:9.0.2-39-20261030 and consumed by
# ../Dockerfile with COPY --from. Build context: this directory plus ff.tar.xz (copied READ-ONLY from the lab
# /tsanalyser/ffmpeg-9.0-stage/ff.tar.xz by the deployer); SHA256 holds the tarball digest (a PENDING line refuses the build).
FROM debian:bookworm-slim AS unpack
COPY ff.tar.xz SHA256 /in/
RUN apt-get update && apt-get install -y --no-install-recommends xz-utils ca-certificates \
 && rm -rf /var/lib/apt/lists/* \
 && cd /in && ! grep -q PENDING SHA256 && sha256sum -c SHA256 \
 && mkdir /out /final && tar -xJf ff.tar.xz -C /out \
 && for t in ffmpeg ffprobe; do p="$(find /out -type f -name "$t" | head -1)"; test -n "$p" && install -m 0755 "$p" "/final/$t"; done \
 && /final/ffmpeg -version | head -1

FROM scratch
COPY --from=unpack /final/ffmpeg /final/ffprobe /
