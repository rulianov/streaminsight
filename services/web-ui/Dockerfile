# web-ui: the monolith's static UI (git baseline 1eab3b9, files copied byte-identically by prepare-context.sh)
# on an unprivileged nginx. Runs as uid 101, port 8080, works with readOnlyRootFilesystem (emptyDir on /tmp).
FROM nginxinc/nginx-unprivileged:1.28.2-alpine3.23-slim
USER root
COPY nginx.conf /etc/nginx/nginx.conf
COPY static/ /usr/share/nginx/html/
COPY static.sha256 /tmp/static.sha256
# Fail the build if any file differs from the baseline checksums, then drop the image's default 50x.html.
RUN cd /usr/share/nginx/html && sha256sum -c /tmp/static.sha256 && rm -f /tmp/static.sha256 50x.html \
 && ls /usr/share/nginx/html | sort | tr '\n' ' ' && echo
USER 101
EXPOSE 8080
STOPSIGNAL SIGQUIT
LABEL org.opencontainers.image.title="web-ui" streaminsight.baseline="1eab3b9"
# Skip the image entrypoint scripts (they template into /etc/nginx/conf.d, which is read-only here).
ENTRYPOINT []
CMD ["nginx", "-g", "daemon off;"]
