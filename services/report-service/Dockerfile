# report-service: API + scheduler image. Installs the UNMODIFIED streamscope package from the git baseline commit (prepare-context.sh puts it
# in baseline/; it must contain streamscope.reporting, i.e. main c3edee3 or later: TBD-main) and the thin report_service package on top.
# Same base image digest as pq-service (already on the node).
ARG BASE_IMAGE=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f
FROM ${BASE_IMAGE}
WORKDIR /opt/report-service
COPY constraints.txt ./
COPY baseline/ ./baseline/
RUN pip install --no-cache-dir -c constraints.txt ./baseline
# PDF (design 8.1): Pango for WeasyPrint and DejaVu for the report font stack, one extra layer, the same as pq-service. Without it the service
# still serves HTML/CSV/XLSX, capabilities say pdf=false and scheduled mails attach XLSX and HTML instead of PDF.
RUN apt-get update && apt-get install -y --no-install-recommends libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir -c constraints.txt "weasyprint>=66,<80"
COPY pyproject.toml VERSION ./
COPY src ./src
COPY tests ./tests
COPY api ./api
RUN pip install --no-cache-dir -c constraints.txt . \
 && python -c "import streamscope.app, streamscope.reporting.api, streamscope.reporting.compute, psycopg, psycopg_pool, openpyxl, report_service.service; from streamscope.reporting import render; print('report-service import ok, pdf', render.pdf_available())" \
 && useradd -u 10001 -M -s /usr/sbin/nologin rp
USER 10001
EXPOSE 8080
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="report-service" streaminsight.baseline="TBD-main"
ENV XDG_CACHE_HOME=/tmp
ENTRYPOINT ["python", "-m", "report_service"]
CMD ["api"]
