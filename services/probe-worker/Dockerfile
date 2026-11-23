# probe-worker: one live source per pod. Installs the UNMODIFIED streamscope package from the baseline commit 1eab3b9
# (prepare-context.sh puts it in baseline/; ProcessWorker, StreamWorker and MonitorManager's command methods are reused) and the thin
# probe_worker package on top. Same base image digest as ts-analysis (already on the node): tini, ffmpeg, srt-live-transmit, ristreceiver.
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/probe-worker
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY api ./api
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.receiver, nats, psutil, probe_worker.child, probe_worker.app; print('probe-worker import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin pw
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="probe-worker" streaminsight.baseline="eabaa42"
# tini (PID 1) reaps orphaned ffmpeg / srt-live-transmit / ristreceiver grandchildren and forwards SIGTERM to the supervisor (PID 2).
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "probe_worker", "run"]
