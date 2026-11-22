# media-ingest-smb 1.0.0: Samba smbd with one share [pq-inbox] (the si-media subPath pq/inbox), accounts rendered from the
# Secret si-upload-accounts (NT hashes only; design 6A.7). The deployer pins the base by digest at build time.
ARG BASE_IMAGE=debian:bookworm-slim
FROM ${BASE_IMAGE}
RUN apt-get update \
 && apt-get install -y --no-install-recommends samba \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd -g 10001 si && useradd -u 10001 -g si -M -s /usr/sbin/nologin si \
 && groupadd siup-smb && mkdir -p /srv/upload/inbox
COPY entrypoint.sh /usr/local/bin/si-smb-entrypoint
RUN chmod 0755 /usr/local/bin/si-smb-entrypoint
EXPOSE 445
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="media-ingest-smb"
ENTRYPOINT ["/usr/local/bin/si-smb-entrypoint"]
