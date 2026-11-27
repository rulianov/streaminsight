# node-agent: one process, no database, no Kubernetes API, no streamscope baseline (the legacy counter readers are vendored byte for byte, see
# src/node_agent/legacy_vendored.py). Same base image digest as the other services (already on the node; Python 3.12, psutil present). Design
# docs/design/cycle15-health-service.md section 3 proposed a slimmer `si-python-base`; no new base image is introduced (deviation D1 in archive/cycles-0-25:docs/cycle15-implementation.md).
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/node-agent
COPY constraints.txt ./
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY api ./api
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import psutil, nats, node_agent.__main__; print('node-agent import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin na
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001
EXPOSE 9479
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="node-agent"
ENTRYPOINT ["python", "-m", "node_agent"]
