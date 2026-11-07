# source-controller: the LiveSource operator. Same base image digest as the other services (already on the node; Python 3.12). No streamscope
# baseline: the operator never imports the monolith. The pod template and its variants are the UNCHANGED cycle 12 files from deploy/probe-worker
# (prepare-context.sh copies them to templates/), so a probe sees the same annotations, env and mounts whoever created it.
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/source-controller
COPY constraints.txt ./
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY templates ./templates
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import kopf, kubernetes, nats, yaml, source_controller.operator; print('source-controller import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin sc
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 SC_TEMPLATE_DIR=/opt/source-controller/templates
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="source-controller"
ENTRYPOINT ["python", "-m", "source_controller"]
CMD ["run"]
