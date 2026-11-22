# media-inspector: API + proxy worker image. Installs the UNMODIFIED streamscope package from git baseline 1eab3b9
# (prepare-context.sh puts it in baseline/) and the thin media_inspector package on top.
# Same base image digest as media-batch and pq-service (ffmpeg, ffprobe, ccextractor 0.94, tesseract + eng).
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/media-inspector
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.media, streamscope.monitor, streamscope.app, media_inspector; print('media-inspector import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin mi
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="media-inspector" streaminsight.baseline="d8d1c6d"
ENTRYPOINT ["python", "-m", "media_inspector"]
CMD ["api"]
