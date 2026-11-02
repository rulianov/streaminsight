# si-media-base

Pinned media toolchain on `python:3.12-slim-bookworm`: FFmpeg 9.0.2 (libvmaf 3.0.0, SRT 1.5.4, librist 0.2.11),
`srt-live-transmit`, `ristreceiver`, `ccextractor` 0.94, `tesseract` + `eng`. See `docs/migration-plan.md` 10.2/D7.

Known risks (not buildable offline; verify on the first Kaniko run): Debian package names of runtime libs
(`libx265-199`, `libvpx7`, `libdav1d6`, `libmbedtls14`) and the ccextractor 0.94 CMake build (uses -DWITHOUT_RUST=ON).
No non-free codecs (fdk-aac) are built. Build: `deploy/kaniko/build.sh si-media-base services/si-media-base <tag>`.
