# si-media-base: Python 3.12 + pinned media toolchain (plan 10.2, D7).
# FFmpeg 9.0.2 (libvmaf, libsrt, librist), libvmaf 3.0.0, SRT 1.5.4 (srt-live-transmit),
# librist 0.2.11 (ristreceiver), ccextractor 0.94, tesseract + eng.
# Built by Kaniko (deploy/kaniko). NOT build-tested offline: the deployer's first build is the test.
ARG PY_BASE=python:3.12-slim-bookworm

# ---------- builder ----------
FROM ${PY_BASE} AS build
ARG FFMPEG_VERSION=9.0.2
ARG VMAF_VERSION=3.0.0
ARG SRT_VERSION=1.5.4
ARG LIBRIST_VERSION=0.2.11
ARG CCEXTRACTOR_VERSION=0.94
ENV DEBIAN_FRONTEND=noninteractive PREFIX=/opt/media
RUN apt-get update && apt-get install -y --no-install-recommends \
      build-essential ca-certificates curl git pkg-config cmake meson ninja-build nasm yasm xxd \
      libssl-dev libmbedtls-dev libcjson-dev \
      libx264-dev libx265-dev libvpx-dev libopus-dev libmp3lame-dev libdav1d-dev \
      libass-dev libfreetype-dev libxml2-dev zlib1g-dev \
      libtesseract-dev libleptonica-dev libpng-dev libcurl4-gnutls-dev \
    && rm -rf /var/lib/apt/lists/*
ENV PKG_CONFIG_PATH=${PREFIX}/lib/pkgconfig:${PREFIX}/lib/x86_64-linux-gnu/pkgconfig:${PREFIX}/lib/aarch64-linux-gnu/pkgconfig \
    LD_LIBRARY_PATH=${PREFIX}/lib
WORKDIR /src

# libvmaf (shared library, with built-in models; enable_float is REQUIRED for float_ssim/float_ms_ssim used by pq.py)
RUN curl -fsSL https://github.com/Netflix/vmaf/archive/refs/tags/v${VMAF_VERSION}.tar.gz | tar xz \
 && cd vmaf-${VMAF_VERSION}/libvmaf \
 && meson setup build --buildtype=release --prefix=${PREFIX} --libdir=lib -Dbuilt_in_models=true -Denable_float=true -Denable_tests=false -Denable_docs=false \
 && ninja -C build install

# SRT (apps provide srt-live-transmit)
RUN curl -fsSL https://github.com/Haivision/srt/archive/refs/tags/v${SRT_VERSION}.tar.gz | tar xz \
 && cmake -S srt-${SRT_VERSION} -B srt-build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=${PREFIX} \
      -DCMAKE_INSTALL_LIBDIR=lib -DENABLE_APPS=ON -DENABLE_SHARED=ON -DENABLE_STATIC=OFF -DENABLE_ENCRYPTION=ON \
 && cmake --build srt-build -j"$(nproc)" && cmake --install srt-build

# librist (ristreceiver, ristsender)
RUN curl -fsSL https://code.videolan.org/rist/librist/-/archive/v${LIBRIST_VERSION}/librist-v${LIBRIST_VERSION}.tar.gz | tar xz \
 && cd librist-v${LIBRIST_VERSION} \
 && meson setup build --buildtype=release --prefix=${PREFIX} --libdir=lib -Dbuilt_tools=true -Dtest=false \
 && ninja -C build install

# FFmpeg
RUN curl -fsSL https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz | tar xJ \
 && cd ffmpeg-${FFMPEG_VERSION} \
 && ./configure --prefix=${PREFIX} --enable-gpl --enable-version3 \
      --enable-libvmaf --enable-libsrt --enable-librist \
      --enable-libx264 --enable-libx265 --enable-libvpx --enable-libdav1d --enable-libopus --enable-libmp3lame \
      --enable-libass --enable-libfreetype --enable-libxml2 --enable-openssl \
      --disable-doc --disable-debug --extra-ldflags="-Wl,-rpath,${PREFIX}/lib" \
 && make -j"$(nproc)" && make install

# ccextractor (CMake build of the C sources; OCR on, hardsubx off; Rust part off because the
# 0.94 CMake builds src/rust with cargo by default and this image has no Rust toolchain)
RUN curl -fsSL https://github.com/CCExtractor/ccextractor/archive/refs/tags/v${CCEXTRACTOR_VERSION}.tar.gz | tar xz \
 && cd ccextractor-${CCEXTRACTOR_VERSION} \
 && cmake -S src -B build -DCMAKE_BUILD_TYPE=Release -DCMAKE_INSTALL_PREFIX=${PREFIX} -DWITH_OCR=ON -DWITH_HARDSUBX=OFF -DWITHOUT_RUST=ON \
 && cmake --build build -j"$(nproc)" \
 && install -D build/ccextractor ${PREFIX}/bin/ccextractor

# ---------- runtime ----------
FROM ${PY_BASE}
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates tini libssl3 libmbedtls14 libmbedx509-1 libmbedcrypto7 libcjson1 \
      libx264-164 libx265-199 libvpx7 libopus0 libmp3lame0 libdav1d6 \
      libass9 libfreetype6 libxml2 \
      tesseract-ocr tesseract-ocr-eng libtesseract5 liblept5 libpng16-16 libcurl3-gnutls \
    && rm -rf /var/lib/apt/lists/*
COPY --from=build /opt/media /opt/media
RUN echo /opt/media/lib > /etc/ld.so.conf.d/media.conf && ldconfig \
 && for b in /opt/media/bin/*; do ln -sf "$b" /usr/local/bin/"$(basename "$b")"; done
# Fail the build if a D7 tool is missing or a shared library is unresolved
RUN ! ldd /opt/media/bin/* /opt/media/lib/*.so* 2>/dev/null | grep 'not found'
RUN for t in ffmpeg ffprobe srt-live-transmit ristreceiver ccextractor tesseract tini; do command -v "$t" >/dev/null || { echo "missing tool: $t" >&2; exit 1; }; done
RUN ffmpeg -hide_banner -filters | grep -q libvmaf && ffmpeg -hide_banner -version | head -1
LABEL org.opencontainers.image.title="si-media-base" \
      streaminsight.ffmpeg="9.0.2" streaminsight.srt="1.5.4" streaminsight.librist="0.2.11" \
      streaminsight.ccextractor="0.94" streaminsight.libvmaf="3.0.0"
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["bash"]
