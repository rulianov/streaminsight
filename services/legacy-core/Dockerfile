# legacy-core: the streamscope monolith at the git BASELINE commit (0.14.1 = 0.14.0 + UI theme/icon; 1eab3b9 is 0.14.0),
# on si-media-base (Python 3.12, D6/D7). Build context is produced by prepare-context.sh.
ARG BASE_IMAGE=si-media-base:latest
# prepare-context.sh rewrites the default below to the resolved baseline commit.
ARG BASELINE=unset
FROM ${BASE_IMAGE}
ARG BASELINE
WORKDIR /opt/streamscope
COPY pyproject.toml ./
COPY src ./src
COPY tests ./tests
COPY config.example.json ./config.example.json
RUN pip install --no-cache-dir . \
 && mkdir -p /var/lib/streamscope /etc/streamscope \
 && python -c "import streamscope; print('streamscope import ok')"
# Deployed differences (D4/D5): container listens on 8080 (config), data in /var/lib/streamscope.
# The config file is NOT baked in: the Helm chart seeds it onto the data PVC.
EXPOSE 8080
VOLUME ["/var/lib/streamscope"]
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="legacy-core" streaminsight.baseline="${BASELINE}"
CMD ["streamscope", "--config", "/var/lib/streamscope/config/config.json"]
