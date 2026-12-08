#!/usr/bin/env bash
# Shared by the Dialo server scripts: where everything lives, and how docker compose is called.
# Sourced, not run. Every script that sources it runs with `set -euo pipefail`.
# shellcheck disable=SC2034  # the paths below are used by the scripts that source this file

DIALO_HOME="${DIALO_HOME:-/opt/dialo}"
REPO="$DIALO_HOME/repo"                       # git clone of the Dialo fork (branch: dialo)
ENV_FILE="$DIALO_HOME/.env"                   # the ONE settings file (secrets: chmod 600, never in git)
BACKUP_DIR="$DIALO_HOME/backups"
STATE_DIR="$DIALO_HOME/state"
HETZNER="$REPO/dialo/deploy/hetzner"
COMPOSE_DIR="$REPO/deploy/compose"
PROJECT="vexa-v012"                           # the engine compose file's project name (volume prefix)

# docker compose for the whole system: the engine's compose file + Dialo's production layer.
# DIALO_VERSION picks the Dialo image: the one deploy.sh last started, unless the caller sets it.
dc() {
  DIALO_VERSION="${DIALO_VERSION:-$(cat "$STATE_DIR/dialo-version" 2>/dev/null || echo latest)}" \
  docker compose --project-directory "$COMPOSE_DIR" --env-file "$ENV_FILE" \
    -f "$COMPOSE_DIR/docker-compose.yml" -f "$HETZNER/docker-compose.prod.yml" "$@"
}

log() { printf '[%s] %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
die() { log "ERROR: $*" >&2; exit 1; }

# The value of KEY in the settings file ('' when absent). Never print the result of a secret.
env_get() {
  [ -f "$ENV_FILE" ] || { printf ''; return 0; }
  grep -E "^$1=" "$ENV_FILE" | tail -n 1 | cut -d= -f2- || true
}

# Set KEY=VALUE in the settings file, replacing an existing line or appending one.
env_set() {
  local key="$1" value="$2" tmp
  tmp="$(mktemp "$ENV_FILE.XXXXXX")"
  if grep -qE "^$key=" "$ENV_FILE"; then
    K="$key" V="$value" awk 'index($0, ENVIRON["K"] "=") == 1 { print ENVIRON["K"] "=" ENVIRON["V"]; next } { print }' \
      "$ENV_FILE" > "$tmp"
  else
    cat "$ENV_FILE" > "$tmp"
    printf '%s=%s\n' "$key" "$value" >> "$tmp"
  fi
  chmod 600 "$tmp"
  mv "$tmp" "$ENV_FILE"
}

# A docker volume's folder on this server (backups and restores read and write it directly).
volume_path() {
  docker volume inspect -f '{{.Mountpoint}}' "${PROJECT}_$1"
}

require_root() { [ "$(id -u)" -eq 0 ] || die "run this as root (sudo $0)"; }
