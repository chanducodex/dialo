#!/usr/bin/env bash
# Restore Dialo from a backup folder. This REPLACES the current data: the engine database, Dialo's
# databases, the recordings and the workspaces. Run as the dialo user:
#
#   restore.sh /opt/dialo/backups/daily/20261208T023000Z            # asks you to type RESTORE
#   restore.sh /opt/dialo/backups/daily/20261208T023000Z --with-settings   # also puts back the .env
#
# A fresh server: run bootstrap.sh, copy the backup folder to /opt/dialo/backups/, run restore.sh
# with --with-settings, then deploy.sh. Before replacing anything, it takes a backup of what is there now.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

source_dir="${1:-}"
with_settings="${2:-}"
[ -n "$source_dir" ] && [ -d "$source_dir" ] || die "usage: $0 <backup folder> [--with-settings]"
[ -s "$source_dir/engine.dump" ] || die "$source_dir has no engine.dump: not a Dialo backup"
source_dir="$(cd "$source_dir" && pwd)"

printf 'This replaces ALL current Dialo data with the backup in\n  %s\nType RESTORE to continue: ' "$source_dir"
read -r answer
[ "$answer" = "RESTORE" ] || die "cancelled"

if [ "$with_settings" = "--with-settings" ]; then
  install -m 600 "$source_dir/settings.env" "$ENV_FILE"
  log "settings restored"
fi
ln -sfn "$ENV_FILE" "$COMPOSE_DIR/.env"

if grep -qx postgres <<< "$(dc ps --status running --services 2>/dev/null)"; then
  log "backing up the current data first"
  "$HETZNER/scripts/backup.sh"
fi

log "stopping the apps (the database keeps running)"
dc up -d --no-build postgres
dc stop dialo caddy gateway meeting-api admin-api runtime agent-api flows-api mcp 2>/dev/null || true

log "engine database"
dc exec -T postgres sh -c 'dropdb -U "$POSTGRES_USER" --if-exists "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'
dc exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner' < "$source_dir/engine.dump"

log "Dialo databases, recordings and workspaces"
docker image inspect dialo/backup-tools:1 >/dev/null 2>&1 \
  || printf 'FROM alpine:3.20\nRUN apk add --no-cache sqlite rsync\n' | docker build --quiet -t dialo/backup-tools:1 - >/dev/null
for volume in dialo-data storage-data agent-workspaces; do
  docker volume create "${PROJECT}_$volume" >/dev/null
done
docker run --rm \
  -v "${PROJECT}_dialo-data:/dialo" -v "${PROJECT}_storage-data:/storage" -v "${PROJECT}_agent-workspaces:/workspaces" \
  -v "$source_dir:/backup:ro" dialo/backup-tools:1 sh -euc '
    rm -f /dialo/*.db /dialo/*.db-journal /dialo/*.db-wal /dialo/*.db-shm
    cp /backup/dialo/*.db /dialo/ && chown 10001:10001 /dialo/*.db
    rsync -a --delete /backup/storage/ /storage/
    rsync -a --delete /backup/workspaces/ /workspaces/
  '

if docker image inspect "dialo/app:$(cat "$STATE_DIR/dialo-version" 2>/dev/null || echo none)" >/dev/null 2>&1; then
  log "starting everything"
  DIALO_VERSION="$(cat "$STATE_DIR/dialo-version")" dc up -d --no-build --wait --wait-timeout 420
else
  log "data restored. Dialo isn't built on this server yet: run deploy.sh now"
fi
log "restored from $source_dir (code version at backup time: $(cat "$source_dir/commit" 2>/dev/null || echo unknown))"
