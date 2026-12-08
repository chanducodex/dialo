# The bot with meeting video recording, layered on an audio-only bot image.
#
#   docker build -t vexaai/vexa-bot:v0.12.29-dialo-video-lgpl .
#
# BASE_IMAGE must be an audio-only bot image (the one the runtime spawned before video).
#
# ffmpeg is built here from the official FFmpeg source release as an LGPL-2.1-or-later build:
# --disable-gpl and --disable-nonfree, nothing auto-detected, and only the parts this needs (x11grab
# via libxcb, the libvpx VP9 and libopus encoders, WebM/Matroska). libvpx and libopus are BSD-3-Clause
# and libxcb is MIT; all three are already in the base image. No GPL component ships.
ARG BASE_IMAGE=vexaai/vexa-bot:v0.12.29-fakecam-audio-only

FROM ${BASE_IMAGE} AS ffmpeg-build
# FFmpeg 7.1.1. The SHA-256 below was taken after checking the release signature (ffmpeg-7.1.1.tar.xz.asc)
# with the FFmpeg release signing key, fingerprint FCF9 86EA 15E6 E293 A564 4F10 B432 2F04 D676 58D8.
ARG FFMPEG_VERSION=7.1.1
ARG FFMPEG_SHA256=733984395e0dbbe5c046abda2dc49a5544e7e0e1e2366bba849222ae9e3a03b1
USER root
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential nasm pkg-config ca-certificates curl xz-utils \
      libvpx-dev libopus-dev libxcb1-dev libxcb-shm0-dev libxcb-xfixes0-dev \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /build
RUN curl -fsSLo ffmpeg.tar.xz "https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz" \
 && echo "${FFMPEG_SHA256}  ffmpeg.tar.xz" | sha256sum -c - \
 && tar xf ffmpeg.tar.xz
WORKDIR /build/ffmpeg-${FFMPEG_VERSION}
RUN ./configure --prefix=/opt/dialo-ffmpeg \
      --disable-gpl --disable-nonfree --disable-autodetect --disable-everything \
      --disable-debug --disable-doc --disable-ffplay --disable-shared --enable-static \
      --enable-libvpx --enable-libopus --enable-libxcb --enable-libxcb-shm --enable-libxcb-xfixes \
      --enable-indev=xcbgrab --enable-indev=lavfi \
      --enable-encoder=libvpx_vp9 --enable-encoder=libopus \
      --enable-decoder=vp9 --enable-decoder=opus --enable-decoder=rawvideo --enable-decoder=wrapped_avframe \
      --enable-decoder=pcm_s16le --enable-decoder=pcm_s32le --enable-decoder=pcm_f32le --enable-decoder=pcm_f64le \
      --enable-muxer=webm --enable-muxer=matroska --enable-demuxer=matroska \
      --enable-parser=vp9 --enable-parser=opus \
      --enable-bsf=vp9_superframe --enable-bsf=vp9_superframe_split \
      --enable-protocol=file --enable-protocol=pipe \
      --enable-filter=scale --enable-filter=format --enable-filter=null --enable-filter=anull \
      --enable-filter=aresample --enable-filter=aformat --enable-filter=sine --enable-filter=testsrc2 \
 && make -j"$(nproc)" \
 && make install
RUN mkdir -p /opt/dialo-ffmpeg/share/licenses \
 && cp COPYING.LGPLv2.1 /opt/dialo-ffmpeg/share/licenses/FFmpeg-LGPL-2.1.txt \
 && { echo "FFmpeg ${FFMPEG_VERSION}, LGPL-2.1-or-later, unmodified official source:"; \
      echo "  https://ffmpeg.org/releases/ffmpeg-${FFMPEG_VERSION}.tar.xz"; \
      echo "  sha256 ${FFMPEG_SHA256}"; \
      echo "Built with:"; /opt/dialo-ffmpeg/bin/ffmpeg -hide_banner -buildconf; } \
      > /opt/dialo-ffmpeg/share/licenses/SOURCE.txt \
 && /opt/dialo-ffmpeg/bin/ffmpeg -hide_banner -L | grep -q "Lesser General Public" \
 && ! /opt/dialo-ffmpeg/bin/ffmpeg -hide_banner -buildconf | grep -qE "enable-(gpl|nonfree|version3)"

FROM ${BASE_IMAGE}
USER root
COPY --from=ffmpeg-build /opt/dialo-ffmpeg /opt/dialo-ffmpeg
RUN ln -sf /opt/dialo-ffmpeg/bin/ffmpeg /usr/local/bin/ffmpeg \
 && ln -sf /opt/dialo-ffmpeg/bin/ffprobe /usr/local/bin/ffprobe \
 && ffmpeg -hide_banner -devices 2>/dev/null | grep -q x11grab \
 && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libvpx-vp9 \
 && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libopus \
 && ffmpeg -hide_banner -L | grep -q "Lesser General Public"

COPY video-capture.ts patch-index-video.mjs /tmp/dialo-video/
RUN cd /app/core/meetings/services/bot \
 && node_modules/.bin/esbuild /tmp/dialo-video/video-capture.ts --format=esm --platform=node \
      --target=node22 --outfile=dist/video-capture.js \
 && node /tmp/dialo-video/patch-index-video.mjs dist/index.js \
 && node --input-type=module -e "await import('/app/core/meetings/services/bot/dist/video-capture.js'); await import('/app/core/meetings/services/bot/dist/index.js'); console.log('bot modules load')" \
 && rm -rf /tmp/dialo-video
