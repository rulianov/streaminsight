# si-loadgen (cycle 14, TEST ONLY): pacer, multicast and SRT generators, kvsim, synth, guard, driver, collector, nodeprobe, reaper. One image, sub-commands.
# Same base image as the probe images: python, ffmpeg (asset build) and srt-live-transmit. The TS assets are built here (10 s CBR per profile, checked at build time).
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/si-loadgen
COPY constraints.txt ./
COPY pyproject.toml VERSION ./
COPY src ./src
COPY bin ./bin
COPY tests ./tests
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import si_loadgen, nats, psycopg; print('si-loadgen import ok')" \
 && python -m si_loadgen pace --self-test \
 && python -m si_loadgen assets --out /opt/si-loadgen/ts --profiles 5,20,50 \
 && useradd -u 10001 -M -s /usr/sbin/nologin lg \
 && chmod -R a+rX /opt/si-loadgen
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="si-loadgen" streaminsight.bench="c14"
ENTRYPOINT ["/usr/bin/tini", "--", "python", "-m", "si_loadgen"]
CMD ["version"]
