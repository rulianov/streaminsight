# Third-party components

The Apache License 2.0 in `LICENSE` covers the code in this repository. It does not change the licence of anything below.
This list is taken from the Dockerfiles and `constraints.txt` files. Operating-system packages bring further dependencies that are not listed.

## FFmpeg (GPL)

The images contain FFmpeg built **with GPL components, including x264 and x265**. Those binaries are covered by the GPL, not by Apache 2.0.

| Where | Build | Source of the build recipe |
|---|---|---|
| `si-media-base` (base of the service images) | FFmpeg 9.0.2 compiled with `--enable-gpl --enable-version3`, `--enable-libx264 --enable-libx265`, libvmaf, libsrt, librist and others | `services/si-media-base/Dockerfile` |
| `streamscope` (Docker image) | A prebuilt static FFmpeg `n9.0.2-39-g7adfbe40dc-20261030` (GPL v3) replaces the one of the base image | `packaging/docker/ffmpeg-static/Dockerfile`; the archive itself is not in this repository |

Anyone who distributes these images must meet the GPL's conditions, including offering the matching source code. See <https://www.ffmpeg.org/legal.html>.

## Components in the images

Each keeps the licence of its own project.

| Component | Version | Used in |
|---|---|---|
| libvmaf | 3.0.0 | si-media-base |
| SRT | 1.5.4 | si-media-base |
| librist | 0.2.11 | si-media-base |
| CCExtractor | 0.94 | si-media-base |
| x264, x265, libvpx, dav1d, Opus, LAME, libass, FreeType, libxml2, Tesseract, Leptonica, tini, OpenSSL, Mbed TLS | Debian bookworm packages | si-media-base |
| Python | 3.12 (`python:3.12-slim-bookworm`) | si-media-base and images built on it |
| Pango, DejaVu fonts | Debian packages | images that create PDF reports |
| nginx | 1.28.2 (`nginxinc/nginx-unprivileged`) | web-ui |
| OpenSSH server | Debian bookworm package | media-ingest-sftp |
| Samba | Debian bookworm package | media-ingest-smb |
| Python libraries (numpy, openpyxl, psutil, paramiko, smbprotocol, pyftpdlib, weasyprint, psycopg, nats-py, kubernetes, kopf and others) | pinned in `packaging/docker/constraints.txt` and `services/*/constraints.txt` | the respective images |

The Kubernetes platform (PostgreSQL, CloudNativePG, NATS, KEDA, a Gateway controller) is installed from its own projects' images and is not redistributed here.
