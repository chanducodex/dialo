#!/usr/bin/env bash
# Build the images that are not published: the patched agent-api, the CPU speech-to-text service,
# the notetaker with wide video recording, and Dialo itself. Run as the dialo user.
set -euo pipefail
. /opt/dialo/repo/dialo/deploy/hetzner/scripts/lib.sh
export DIALO_VERSION="$(git -C "$REPO" rev-parse --short HEAD)"
ln -sfn "$ENV_FILE" "$COMPOSE_DIR/.env"
df -h / | tail -1
log "notetaker video (wide) on the fake-camera base"
docker image inspect dialo/notetaker-base:v0.12.29 >/dev/null 2>&1 \
  || docker build -q -t dialo/notetaker-base:v0.12.29 -f "$REPO/dialo/deploy/bot-fakecam.Dockerfile" "$REPO/dialo/deploy"
# the wide video notetaker is the base of the Chrome for Testing image below; BROWSER_IMAGE is that final image
docker image inspect dialo/notetaker:v0.12.29-video-lgpl-2-wide >/dev/null 2>&1 \
  || docker build --progress=plain -f "$REPO/core/meetings/services/bot/Dockerfile.video" \
       --build-arg BASE_IMAGE=dialo/notetaker-base:v0.12.29 --build-arg BOT_WINDOW=1920,1058 \
       -t dialo/notetaker:v0.12.29-video-lgpl-2-wide "$REPO/core/meetings/services/bot"
log "notetaker without the camera (Teams media fails with one)"
docker build --progress=plain --build-arg BASE=dialo/notetaker:v0.12.29-video-lgpl-2-wide -t dialo/notetaker:v0.12.29-video-lgpl-2-wide-nocam -f /opt/dialo/overlay/Dockerfile.notetaker-nocam /opt/dialo/overlay
log "notetaker on Chrome for Testing 141 (H.264; Teams drops the Playwright-Chromium bot)"
[ -f /opt/dialo/state/cft/chrome-linux64.zip ] && docker build --progress=plain --build-arg BASE=dialo/notetaker:v0.12.29-video-lgpl-2-wide -t dialo/notetaker:v0.12.29-video-cft141 /opt/dialo/state/cft
[ -f /opt/dialo/state/opus/teams-codec-guard.js ] && docker build --progress=plain --build-arg BASE=dialo/notetaker:v0.12.29-video-cft141 -t dialo/notetaker:v0.12.29-video-cft141-opus /opt/dialo/state/opus
log "agent-api (with the workspace file endpoints), transcription (CPU), Dialo"
dc build --progress=plain agent-api transcription dialo
log "Dialo + Claude CLI"
DIALO_IMG="dialo/app:${DIALO_VERSION:-latest}"
docker build --progress=plain --build-arg BASE="$DIALO_IMG" -t "$DIALO_IMG" -f /opt/dialo/overlay/Dockerfile.dialo-claude /opt/dialo/overlay
echo "$DIALO_VERSION" > "$STATE_DIR/dialo-version"
df -h / | tail -1
log "BUILD DONE"
