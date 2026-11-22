# pq-service: API + worker image. Installs the UNMODIFIED streamscope package from git baseline 1eab3b9
# (prepare-context.sh puts it in baseline/) and the thin pq_service adapter package on top.
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/pq-service
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
# PQ reports PDF (cycle 20 W6, design 7.5): Pango for WeasyPrint, DejaVu for the report font stack. One extra layer.
# Without it the service still serves HTML/CSV/XLSX and capabilities say pdf=false.
RUN apt-get update && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir -c constraints.txt "weasyprint>=66,<80"
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.pq, streamscope.pq_jobs, streamscope.framealign, streamscope.pq_report, streamscope.pq_reports, pq_service.reports; from streamscope.reporting import render; print('pq-service import ok, pdf', render.pdf_available())" \
 && useradd -u 10001 -M -s /usr/sbin/nologin pq
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="pq-service" streaminsight.baseline="d8d1c6d"
ENV XDG_CACHE_HOME=/tmp
ENTRYPOINT ["python", "-m", "pq_service"]
CMD ["api"]
