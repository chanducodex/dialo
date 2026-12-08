#!/usr/bin/env bash
# Deploy (or update) Dialo and the meeting engine. Run as the dialo user:
#
#   /opt/dialo/repo/dialo/deploy/hetzner/scripts/deploy.sh              # the latest of branch dialo
#   /opt/dialo/repo/dialo/deploy/hetzner/scripts/deploy.sh <commit|tag>  # a specific version
#
# Steps: fetch the code, check the settings, back up (when already running), pull the engine images,
# build the notetaker and Dialo images, start everything, wait until healthy. If the new version
# doesn't come up healthy it rolls back to the previous code and Dialo image, and exits with an error.
# Database changes are applied by the services themselves when they start (Dialo and the engine
# both migrate their own schemas), which is why a backup is taken first.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

REF="${1:-origin/dialo}"
exec 9>"$STATE_DIR/deploy.lock"
flock -n 9 || die "another deploy is running"

[ -f "$ENV_FILE" ] || die "no settings yet: run prepare-env.sh first"
for key in DIALO_DOMAIN ACME_EMAIL TRANSCRIPTION_SERVICE_TOKEN ANTHROPIC_API_KEY ADMIN_TOKEN; do
  [ -n "$(env_get "$key")" ] || die "$key is empty in $ENV_FILE (run prepare-env.sh, then fill it in)"
done

previous_commit="$(git -C "$REPO" rev-parse HEAD)"
previous_version="$(cat "$STATE_DIR/dialo-version" 2>/dev/null || true)"

log "fetching $REF"
git -C "$REPO" fetch --quiet origin
git -C "$REPO" checkout --quiet --detach "$REF"
commit="$(git -C "$REPO" rev-parse --short HEAD)"
export DIALO_VERSION="$commit"

# The engine's own services read deploy/compose/.env as well; it is the same file.
ln -sfn "$ENV_FILE" "$COMPOSE_DIR/.env"

if [ -n "$previous_version" ] && grep -qx dialo <<< "$(dc ps --status running --services 2>/dev/null)"; then
  log "backing up before the update"
  "$HETZNER/scripts/backup.sh" || die "backup failed; nothing was changed"
fi

log "pulling the engine images"
image_tag="$(env_get IMAGE_TAG)"
mapfile -t pulled < <(dc config --services | grep -vx dialo)
dc pull --quiet "${pulled[@]}"
docker pull --quiet "vexaai/v012-agent-worker:${image_tag}" >/dev/null

log "building the notetaker (first build compiles FFmpeg: about 10-15 minutes, cached afterwards)"
docker build --quiet -t dialo/notetaker-base:v0.12.29 -f "$REPO/dialo/deploy/bot-fakecam.Dockerfile" "$REPO/dialo/deploy" >/dev/null
docker build --quiet --build-arg BASE_IMAGE=dialo/notetaker-base:v0.12.29 \
  -t "$(env_get BROWSER_IMAGE)" "$REPO/dialo/tools/bot-video" >/dev/null

log "building Dialo $commit"
dc build --quiet dialo

rollback() {
  log "the new version is not healthy: rolling back"
  git -C "$REPO" checkout --quiet --detach "$previous_commit"
  if [ -n "$previous_version" ]; then
    DIALO_VERSION="$previous_version" dc up -d --no-build --remove-orphans || true
  fi
  die "deploy of $commit failed and was rolled back to ${previous_version:-nothing}; see: dc logs --tail 100"
}

log "starting"
dc up -d --no-build --remove-orphans --wait --wait-timeout 420 || rollback
dc exec -T dialo python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3220/healthz', timeout=5)" \
  || rollback

echo "$commit" > "$STATE_DIR/dialo-version"
date -u +%Y-%m-%dT%H:%M:%SZ > "$STATE_DIR/deployed-at"
docker image prune -f >/dev/null
log "Dialo $commit is up: https://$(env_get DIALO_DOMAIN)"
