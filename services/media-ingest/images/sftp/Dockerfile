# media-ingest-sftp 1.0.0: OpenSSH internal-sftp, chrooted upload accounts rendered from the Secret si-upload-accounts
# (design 6A.7). Root inside the container (chroot + setuid), capabilities limited by the chart. The deployer pins the base
# by digest at build time (deploy/kaniko/build.sh --build-arg BASE_IMAGE=debian:bookworm-slim@sha256:...).
ARG BASE_IMAGE=debian:bookworm-slim
FROM ${BASE_IMAGE}
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-server \
 && rm -rf /var/lib/apt/lists/* /etc/ssh/ssh_host_* \
 && groupadd -g 10001 si && groupadd siup-sftp \
 && mkdir -p /srv/upload/inbox /run/sshd && chmod 0755 /srv/upload
COPY entrypoint.sh /usr/local/bin/si-sftp-entrypoint
RUN chmod 0755 /usr/local/bin/si-sftp-entrypoint
EXPOSE 2222
STOPSIGNAL SIGTERM
LABEL org.opencontainers.image.title="media-ingest-sftp"
ENTRYPOINT ["/usr/local/bin/si-sftp-entrypoint"]
