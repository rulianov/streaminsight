# probe-gateway: HTTP to per-source command routing. Installs the UNMODIFIED streamscope package from the baseline commit 1eab3b9
# (prepare-context.sh puts it in baseline/; ApiHandler is subclassed) and the thin probe_gateway package on top.
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/probe-gateway
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY api ./api
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.app, nats, kubernetes, probe_gateway; print('probe-gateway import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin pg
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="probe-gateway" streaminsight.baseline="1eab3b9"
ENTRYPOINT ["python", "-m", "probe_gateway"]
CMD ["api"]
