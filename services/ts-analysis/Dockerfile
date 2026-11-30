# ts-analysis: API + worker image. Installs the UNMODIFIED streamscope package from the git BASELINE of prepare-context.sh
# (prepare-context.sh puts it in baseline/) and the thin ts_analysis package on top.
# Same base image digest as media-batch / media-inspector: ffprobe must be the same binary, because analyze_file embeds
# the ffprobe output in the report.
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/ts-analysis
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY api ./api
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.app, streamscope.worker, streamscope.analyzer, nats, ts_analysis; print('ts-analysis import ok')" \
 && useradd -u 10001 -M -s /usr/sbin/nologin ta
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="ts-analysis" streaminsight.baseline="5bad555"
ENTRYPOINT ["python", "-m", "ts_analysis"]
CMD ["api"]
