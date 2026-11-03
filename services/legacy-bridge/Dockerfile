# legacy-bridge: read-only SQLite tailer. Needs only the stdlib sqlite3 (>= 3.22.0, checked at build) and nats-py.
# Same base image digest as ts-analysis / alarm-service (already on the node, Python 3.12).
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/legacy-bridge
COPY constraints.txt ./
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY api ./api
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import sqlite3, nats, legacy_bridge; assert sqlite3.sqlite_version_info >= (3, 22, 0), sqlite3.sqlite_version; print('legacy-bridge import ok, sqlite', sqlite3.sqlite_version)" \
 && useradd -u 10001 -M -s /usr/sbin/nologin lb
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="legacy-bridge"
ENTRYPOINT ["python", "-m", "legacy_bridge"]
