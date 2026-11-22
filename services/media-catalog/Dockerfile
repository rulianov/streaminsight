# media-catalog: API image. Installs the UNMODIFIED streamscope package from git baseline 1eab3b9
# (prepare-context.sh puts it in baseline/) and the thin media_catalog package on top.
# Same base image digest as media-batch, media-inspector and pq-service (not needed by the catalog; reused so the layers are already on the node).
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/media-catalog
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY api ./api
COPY src ./src
COPY tests ./tests
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.monitor, streamscope.app, media_catalog; print('media-catalog import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin mc
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="media-catalog" streaminsight.baseline="d8d1c6d"
ENTRYPOINT ["python", "-m", "media_catalog"]
CMD ["api"]
