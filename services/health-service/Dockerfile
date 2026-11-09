# health-service: one image for `run` and `migrate`. Installs the UNMODIFIED streamscope package from the baseline commit 1eab3b9
# (prepare-context.sh puts it in baseline/; ApiHandler is subclassed, public_config is reused, tests/test_vendored.py compares the vendored rule code with
# baseline/src/streamscope/health.py) and the thin health_service package on top. Same base image digest as the other services.
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/health-service
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY tools ./tools
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.app, nats, psycopg, psycopg_pool, kubernetes, psutil, health_service.run; import zoneinfo; zoneinfo.ZoneInfo('America/New_York'); print('health-service import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin hs
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HS_BASELINE_HEALTH=/opt/health-service/baseline/src/streamscope/health.py
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="health-service" streaminsight.baseline="1eab3b9"
ENTRYPOINT ["python", "-m", "health_service"]
CMD ["run"]
