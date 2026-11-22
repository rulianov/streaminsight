# source-registry: API + follower image. Installs the UNMODIFIED streamscope package from the baseline commit 1eab3b9
# (prepare-context.sh puts it in baseline/; ApiHandler and the MonitorManager config methods are reused as they are) and the thin
# source_registry package on top. Same base image digest as alarm-service / ts-analysis (already on the node).
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/source-registry
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY api ./api
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.app, kubernetes, openpyxl, xlwt, xlrd, source_registry; print('source-registry import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin sr
# The API runs as uid 10001. The follower Deployment overrides runAsUser to 0 (config.json is root:root 0600) with all capabilities
# dropped and the PVC mounted read-only; the image itself stays non-root by default.
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="source-registry" streaminsight.baseline="d8d1c6d"
ENTRYPOINT ["python", "-m", "source_registry"]
CMD ["api"]
