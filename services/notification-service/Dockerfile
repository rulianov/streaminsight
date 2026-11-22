# notification-service: one image for `run`, `migrate` and `import`. Installs the UNMODIFIED streamscope package from the baseline commit d4a0425
# (prepare-context.sh puts it in baseline/; ApiHandler is subclassed and tests/test_vendored.py compares the vendored notifier functions with
# baseline/src/streamscope/notify.py) and the thin notification_service package on top. Same base image digest as the other services.
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/notification-service
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY api ./api
COPY tools ./tools
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import smtplib, ssl, streamscope.app, nats, psycopg, psycopg_pool, kubernetes, notification_service.run; import zoneinfo; zoneinfo.ZoneInfo('America/New_York'); print('notification-service import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin nt
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 NT_BASELINE_NOTIFY=/opt/notification-service/baseline/src/streamscope/notify.py
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="notification-service" streaminsight.baseline="d8d1c6d"
ENTRYPOINT ["python", "-m", "notification_service"]
CMD ["run"]
