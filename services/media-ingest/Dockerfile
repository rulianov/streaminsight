# media-ingest: API + transfer workers + inbox watcher, and the FTPS upload-server pod (`python -m media_ingest ftp`).
# Installs the UNMODIFIED streamscope package from the cycle 20 git baseline (prepare-context.sh puts it in baseline/) and the
# thin media_ingest package on top. No media tools are needed; the base is the shared si-media-base (layers already on the node).
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/media-ingest
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.ingest, streamscope.upload_servers, streamscope.ftpserver, streamscope.inbox, paramiko, smbclient, pyftpdlib, OpenSSL, media_ingest.api; print('media-ingest import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin mi
USER 10001
EXPOSE 8080 2121
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="media-ingest"
ENTRYPOINT ["python", "-m", "media_ingest"]
CMD ["api"]
