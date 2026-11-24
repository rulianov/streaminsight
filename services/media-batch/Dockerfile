# media-batch: API + worker image. Installs the UNMODIFIED streamscope package from the git BASELINE of prepare-context.sh
# (prepare-context.sh puts it in baseline/) and the thin media_batch adapter package on top.
# Same base image digest as pq-service (ffmpeg, ffprobe, ccextractor 0.94, tesseract + eng).
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/media-batch
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.media_jobs, streamscope.monitor, streamscope.app, media_batch; print('media-batch import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin mb
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="media-batch" streaminsight.baseline="59a07b5"
ENTRYPOINT ["python", "-m", "media_batch"]
CMD ["api"]
