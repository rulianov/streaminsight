# StreamInsight monolith (streamscope) as one container for a dedicated Docker host (cycle 31, W2).
# Design: docs/design/cycle31-monolith-docker.md section 3.2. Built by Kaniko in the k3s cluster (packaging/docker/kaniko/build.sh);
# NOT build-tested here (no Docker host was available when this was written): the first Kaniko build is the test.
#
# Build context: produced by packaging/docker/prepare-context.sh (pyproject.toml src tests packaging/upload-servers
# constraints.txt si-healthcheck selftest.py share-page VERSION).
# Build args (the first two have no defaults on purpose; an unpinned base or FFmpeg would change PQ timing and the media cache key):
#   BASE_IMAGE   si-media-base pinned by digest, e.g. <ecr>/streaminsight/si-media-base@sha256:...
#   FFMPEG_IMAGE scratch image holding the static ffmpeg/ffprobe (packaging/docker/ffmpeg-static), e.g.
#                <ecr>/streaminsight/ffmpeg-static:9.0.2-39-20261030
#   FFMPEG_MTIME mtime (epoch seconds) of /usr/local/bin/ffmpeg on the native install; media._decoder_revision() keys the
#                decode cache on path, size and mtime, so the same value keeps an existing cache valid after migration.
#                Optional: when empty, the files keep the mtime they have in FFMPEG_IMAGE (the same for every build from that image).
ARG BASE_IMAGE
ARG FFMPEG_IMAGE

FROM ${FFMPEG_IMAGE} AS ffmpeg

FROM ${BASE_IMAGE}
ARG FFMPEG_MTIME
ARG FFMPEG_SIZE=173534088
ARG FFMPEG_BUILD=n9.0.2-39-g7adfbe40dc-20261030
ARG VERSION=unknown
ARG COMMIT=unknown
ARG BASE_DIGEST=unknown
ENV DEBIAN_FRONTEND=noninteractive

# Runtime libraries not in si-media-base: pango (weasyprint PDF reports), tzdata (TZ from .env), libcap2-bin (setcap/getcap),
# util-linux (ionice). Fonts for the PDF reports.
RUN apt-get update && apt-get install -y --no-install-recommends \
      libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core tzdata libcap2-bin util-linux \
    && rm -rf /var/lib/apt/lists/*

# The same static FFmpeg build the native install runs (replaces the si-media-base build/symlinks), original mtime kept.
RUN rm -f /usr/local/bin/ffmpeg /usr/local/bin/ffprobe
COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/
RUN chmod 0755 /usr/local/bin/ffmpeg /usr/local/bin/ffprobe \
 && test "$(stat -L -c %s /usr/local/bin/ffmpeg)" = "${FFMPEG_SIZE}" \
 && { [ -z "${FFMPEG_MTIME}" ] || touch -d "@${FFMPEG_MTIME}" /usr/local/bin/ffmpeg /usr/local/bin/ffprobe; } \
 && /usr/local/bin/ffmpeg -version | head -1 | grep -F "${FFMPEG_BUILD}"

WORKDIR /opt/streamscope
COPY pyproject.toml constraints.txt ./
COPY src ./src
COPY tests ./tests
COPY packaging/upload-servers ./packaging/upload-servers
COPY selftest.py ./selftest.py
# 2.5.0: the files of the read-only page (nothing listens for it unless a share port is configured)
COPY share-page /usr/share/streaminsight/share
RUN pip install --no-cache-dir -c constraints.txt ".[ingest,upload-servers,pdf]" \
 && python -m compileall -q "$(python -c 'import streamscope, os; print(os.path.dirname(streamscope.__file__))')"

COPY si-healthcheck /usr/local/bin/si-healthcheck
RUN chmod 0755 /usr/local/bin/si-healthcheck

# Bind privilege for ports 80 and 21 as a non-root user: file capability on the real interpreter, used together with
# cap_add NET_BIND_SERVICE (WITHOUT no-new-privileges: the kernel ignores file capabilities under it). Re-check on the PULLED image (gate S2):
# Kaniko must keep the security.capability xattr. A file capability puts python in secure-exec mode (LD_LIBRARY_PATH is
# ignored for the interpreter itself), hence the import smoke test right after setcap.
RUN PY="$(readlink -f "$(command -v python3.12 || command -v python3)")" \
 && setcap cap_net_bind_service=+ep "$PY" \
 && getcap "$PY" | grep -q cap_net_bind_service \
 && "$PY" -c "import ssl, sqlite3, ctypes; print('setcap python ok')"

# Self-test stage: fails the build when the toolchain is incomplete or the legacy suite does not pass. tests/ is not a package, so
# selftest.py loads tests/test_*.py as top-level modules and excludes one known-flaky UDP-loopback test (see selftest.py).
RUN streamscope --help >/dev/null \
 && for t in ffmpeg ffprobe srt-live-transmit ristreceiver ccextractor tesseract ionice nice; do command -v "$t" >/dev/null || { echo "missing tool: $t" >&2; exit 1; }; done \
 && ffmpeg -hide_banner -filters | grep -q libvmaf \
 && for f in blackdetect freezedetect silencedetect; do ffmpeg -hide_banner -filters | grep -q " $f " || { echo "missing filter: $f" >&2; exit 1; }; done \
 && python -c "import weasyprint, paramiko, smbprotocol, pyftpdlib" \
 && (cd tests && python ../selftest.py) \
 && rm -rf /opt/streamscope/tests /opt/streamscope/src /opt/streamscope/packaging /opt/streamscope/selftest.py

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp XDG_CACHE_HOME=/tmp/.cache \
    STREAMSCOPE_DEPLOYMENT=docker STREAMSCOPE_SHARE_STATIC=/usr/share/streaminsight/share
# No VOLUME, no baked config, no USER (the uid:gid comes from .env so files stay owned like the native install).
WORKDIR /
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="streamscope" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${COMMIT}" \
      streaminsight.ffmpeg-build="${FFMPEG_BUILD}" \
      streaminsight.base-digest="${BASE_DIGEST}"
CMD ["streamscope", "--config", "/etc/streamscope/config.json"]
