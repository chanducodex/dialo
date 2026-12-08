# Dialo web app. Build from the dialo/ folder so the brand assets come along:
#
#   docker build -f intelligence/Dockerfile -t dialo/app:local .        (run inside dialo/)
#
# Layout inside the image mirrors the repo (/app/intelligence/src/dialo_intel, /app/brand/svg),
# because the app finds the brand files at dialo_intel/../../../brand/svg.
# No secrets are baked in: every key arrives as an environment variable at run time.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm

# ffmpeg, which cuts a clip link's recording down to only the clip. It is an LGPL-2.1-or-later build from the
# same official FFmpeg 7.1.1 release as the notetaker's (dialo/tools/bot-video): the same signature-checked
# SHA-256, --disable-gpl --disable-nonfree --disable-autodetect --disable-everything, then only what a cut
# needs. That build can't simply be copied in: it leaves out the trim/atrim filters, without which ffmpeg
# refuses -ss/-t when re-encoding, and it links the bot base image's own libvpx/libopus/libxcb. Debian's
# ffmpeg package is not used: it is built with GPL parts (libx264, libx265, libpostproc).
# libvpx and libopus are BSD-3-Clause; they come from Debian and are linked dynamically (libvpx7, libopus0 below).
FROM ${PYTHON_IMAGE} AS ffmpeg-build
ARG FFMPEG_VERSION=7.1.1
ARG FFMPEG_SHA256=733984395e0dbbe5c046abda2dc49a5544e7e0e1e2366bba849222ae9e3a03b1
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential nasm pkg-config ca-certificates curl xz-utils \
      libvpx-dev libopus-dev \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSLo ffmpeg.tar.xz "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" \
 && echo "${FFMPEG_SHA256}  ffmpeg.tar.xz" | sha256sum -c - \
 && tar xf ffmpeg.tar.xz
WORKDIR /build/ffmpeg-${FFMPEG_VERSION}
RUN ./configure --prefix=/opt/dialo-ffmpeg \
      --disable-gpl --disable-nonfree --disable-autodetect --disable-everything \
      --disable-debug --disable-doc --disable-ffplay --disable-shared --enable-static \
      --enable-libvpx --enable-libopus \
      --enable-encoder=libvpx_vp9 --enable-encoder=libopus \
      --enable-decoder=vp8 --enable-decoder=vp9 --enable-decoder=opus --enable-decoder=vorbis --enable-decoder=aac \
      --enable-decoder=pcm_s16le --enable-decoder=pcm_s32le --enable-decoder=pcm_f32le --enable-decoder=pcm_f64le \
      --enable-demuxer=matroska --enable-demuxer=mov --enable-demuxer=ogg --enable-demuxer=wav --enable-muxer=webm \
      --enable-parser=vp8 --enable-parser=vp9 --enable-parser=opus --enable-parser=aac \
      --enable-bsf=vp9_superframe --enable-bsf=vp9_superframe_split \
      --enable-protocol=file --enable-protocol=pipe \
      --enable-filter=trim --enable-filter=atrim --enable-filter=scale --enable-filter=format \
      --enable-filter=aformat --enable-filter=aresample --enable-filter=null --enable-filter=anull \
      --enable-filter=crop --enable-filter=transpose --enable-filter=hflip --enable-filter=vflip \
      --enable-indev=lavfi --enable-filter=testsrc2 --enable-filter=sine --enable-decoder=wrapped_avframe \
 && make -j"$(nproc)" \
 && make install \
 && rm -rf /opt/dialo-ffmpeg/include /opt/dialo-ffmpeg/lib /opt/dialo-ffmpeg/share/ffmpeg
RUN mkdir -p /opt/dialo-ffmpeg/share/licenses \
 && cp COPYING.LGPLv2.1 /opt/dialo-ffmpeg/share/licenses/FFmpeg-LGPL-2.1.txt \
 && { echo "FFmpeg ${FFMPEG_VERSION}, LGPL-2.1-or-later, unmodified official source:"; \
      echo "  https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz"; \
      echo "  sha256 ${FFMPEG_SHA256}"; \
      echo "Built with:"; /opt/dialo-ffmpeg/bin/ffmpeg -hide_banner -buildconf; } \
      > /opt/dialo-ffmpeg/share/licenses/SOURCE.txt \
 && /opt/dialo-ffmpeg/bin/ffmpeg -hide_banner -L | grep -q "Lesser General Public" \
 && ! /opt/dialo-ffmpeg/bin/ffmpeg -hide_banner -buildconf | grep -qE "enable-(gpl|nonfree|version3)"

FROM ${PYTHON_IMAGE} AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/intelligence/.venv
WORKDIR /app/intelligence
# Dependencies first (cached until the lock file changes), then the app itself.
COPY intelligence/pyproject.toml intelligence/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY intelligence/src ./src
RUN uv sync --frozen --no-dev

FROM ${PYTHON_IMAGE}
RUN groupadd --system --gid 10001 dialo \
 && useradd --system --uid 10001 --gid dialo --home-dir /app --no-create-home dialo \
 && mkdir -p /data && chown dialo:dialo /data
# The clip cutter (see the ffmpeg-build stage) and the two BSD-3-Clause libraries it links.
RUN apt-get update \
 && apt-get install -y --no-install-recommends libvpx7 libopus0 \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ffmpeg-build /opt/dialo-ffmpeg /opt/dialo-ffmpeg
RUN ln -sf /opt/dialo-ffmpeg/bin/ffmpeg /usr/local/bin/ffmpeg \
 && ln -sf /opt/dialo-ffmpeg/bin/ffprobe /usr/local/bin/ffprobe \
 && ffmpeg -hide_banner -L | grep -q "Lesser General Public" \
 && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libvpx-vp9 \
 && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libopus \
 && ffmpeg -hide_banner -filters 2>/dev/null | grep -qE "^ [.A-Z|]+ atrim "
COPY --from=build --chown=dialo:dialo /app/intelligence /app/intelligence
COPY --chown=dialo:dialo brand/svg /app/brand/svg
ENV PATH=/app/intelligence/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    DIALO_DATA_DIR=/data \
    DIALO_HOST=0.0.0.0 \
    DIALO_PORT=3220 \
    DIALO_CAPTIONS=0
# Smoke test: the app's own clip cut, run by this image's ffmpeg, gives exactly the length asked for.
RUN ffmpeg -v error -f lavfi -i testsrc2=s=320x240:r=8:d=6 -f lavfi -i sine=d=6 -pix_fmt yuv420p \
      -c:v libvpx-vp9 -deadline realtime -cpu-used 8 -g 80 -c:a libopus /tmp/smoke.webm \
 && python -c "import subprocess; from pathlib import Path; from dialo_intel.share_clips import FfmpegCutter; \
FfmpegCutter()(Path('/tmp/smoke.webm'), Path('/tmp/clip.webm'), 2.0, 2.0, 'video', cancelled=lambda: False); \
d = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration', '-of', 'csv=p=0', \
'/tmp/clip.webm'], capture_output=True, text=True, check=True).stdout); assert abs(d - 2.0) < 0.05, d" \
 && rm -f /tmp/smoke.webm /tmp/clip.webm
USER dialo
WORKDIR /app/intelligence
VOLUME ["/data"]
EXPOSE 3220
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('DIALO_PORT', '3220') + '/healthz', timeout=4)"]
CMD ["dialo", "serve"]
