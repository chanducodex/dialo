#!/usr/bin/env bash
# Create (or complete) /opt/dialo/.env, the one settings file. Safe to run again: it never
# overwrites a value you set, only fills empty ones and replaces published placeholder secrets.
#
# It starts from the engine's documented list (deploy/compose/.env.example), adds Dialo's section
# (dialo/deploy/hetzner/.env.example), mints every secret, applies the production defaults, and
# finally names the values only you can provide. It prints no secret.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

umask 077
if [ ! -f "$ENV_FILE" ]; then
  cp "$COMPOSE_DIR/.env.example" "$ENV_FILE"
  log "created $ENV_FILE from the engine's documented list"
fi
chmod 600 "$ENV_FILE"

# Dialo's keys the engine's list doesn't have: appended, empty, with their comments.
grep -E '^[A-Z_]+=' "$HETZNER/.env.example" | cut -d= -f1 | while read -r key; do
  grep -qE "^$key=" "$ENV_FILE" || printf '%s=\n' "$key" >> "$ENV_FILE"
done

mint_hex() { openssl rand -hex 32; }
mint_key() { openssl rand -hex 10; }          # storage access-key ids: short, alphanumeric

# Secrets: minted when empty or still a published placeholder (the engine refuses those anyway).
mint() {
  local key="$1" maker="$2" current
  current="$(env_get "$key")"
  case "$current" in
    ""|dev-*|changeme|postgres|vexa-access-key|vexa-secret-key|vexa-internal-secret)
      env_set "$key" "$($maker)"; log "minted $key" ;;
    *) log "kept $key" ;;
  esac
}
mint ADMIN_TOKEN mint_hex
mint INTERNAL_API_SECRET mint_hex
mint VEXA_DISPATCH_SIGNING_KEY mint_hex
mint VEXA_FLOWS_API_KEY mint_hex
mint VEXA_FLOWS_TIMELINE_KEY mint_hex
mint VEXA_FLOWS_ADMIN_KEY mint_hex
mint NEXTAUTH_SECRET mint_hex
mint DB_PASSWORD mint_hex
mint MINIO_ACCESS_KEY mint_key
mint MINIO_SECRET_KEY mint_hex

# Production defaults, applied only where the value is empty or the engine's development default.
default() {
  local key="$1" value="$2" current
  current="$(env_get "$key")"
  shift 2
  if [ -z "$current" ] || grep -qxF -- "$current" <<< "$(printf '%s\n' "$@")"; then
    env_set "$key" "$value"; log "set $key"
  fi
}
default TRANSCRIPTION_SERVICE_URL "https://api.groq.com/openai/v1/audio/transcriptions"
default TRANSCRIPTION_MODEL "whisper-large-v3-turbo"
default IMAGE_TAG "v0.12.28" "v012" "dev"
default BROWSER_IMAGE "dialo/notetaker:v0.12.29-video" 'vexaai/vexa-bot:${IMAGE_TAG}'
default VEXA_ENV "production" "development"
default DIALO_BOT_NAME "Dialo Notetaker"
default DEFAULT_BOT_NAME "Dialo Notetaker"
default DIALO_SESSION_COOKIE "dialo_session"
default DOCKER_GID "$(getent group docker | cut -d: -f3)" "0"
# An IP address as the web address takes Let's Encrypt's shortlived profile (6-day certificates Caddy renews).
if [[ "$(env_get DIALO_DOMAIN)" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  default ACME_PROFILE "shortlived" "classic"
else
  default ACME_PROFILE "classic"
fi

# What only you can fill in. Names only, never values.
missing=""
for key in DIALO_DOMAIN ACME_EMAIL TRANSCRIPTION_SERVICE_TOKEN ANTHROPIC_API_KEY DIALO_ALLOWED_EMAIL_DOMAINS \
           DIALO_MS_TENANT_ID DIALO_MS_CLIENT_ID DIALO_MS_CLIENT_SECRET; do
  [ -n "$(env_get "$key")" ] || missing="$missing $key"
done
if [ -n "$missing" ]; then
  log "now edit $ENV_FILE (nano $ENV_FILE) and fill in:$missing"
  log "the Microsoft values are optional (people can sign in with email and password), the others are required"
else
  log "settings complete. Next: $HETZNER/scripts/deploy.sh"
fi
