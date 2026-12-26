# share-service: the read-only page (public port) and /api/shares (management port). Installs the streamscope package from the
# repository's src/ (prepare-context.sh puts it in baseline/), the thin share_service package and the files of the page.
ARG BASE_IMAGE=docker.io/rulianov/streaminsight-si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/share-service
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY page ./page
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.app, streamscope.share, share_service.__main__; print('share-service import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin share
ENV STREAMSCOPE_SHARE_STATIC=/opt/share-service/page PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001
EXPOSE 8080 8081
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="share-service"
ENTRYPOINT ["python", "-m", "share_service"]
