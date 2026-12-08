#!/usr/bin/env bash
# Back up everything Dialo needs to come back: the engine database, Dialo's databases, the meeting
# recordings, the workspaces and the settings file. Runs nightly (systemd timer) and before every
# deploy, as the dialo user. Snapshots are hard-linked, so an unchanged recording costs no extra space.
#
#   /opt/dialo/backups/daily/<time>/    the newest 14
#   /opt/dialo/backups/weekly/<time>/   Sunday's, the newest 8
#
# Optional off-site copy: set BACKUP_REMOTE (e.g. u123456@u123456.your-storagebox.de) and
# BACKUP_REMOTE_DIR in /opt/dialo/.env; see RUNBOOK.md for the one-time SSH key setup.
set -euo pipefail
. "$(dirname "$0")/lib.sh"

KEEP_DAILY=14
KEEP_WEEKLY=8
TOOLS=dialo/backup-tools:1

ts="$(date -u +%Y%m%dT%H%M%SZ)"
daily="$BACKUP_DIR/daily"
mkdir -p "$daily" "$BACKUP_DIR/weekly"
previous="$(find "$daily" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort | tail -n 1)"
target="$daily/$ts"
mkdir -p "$target"
done_ok=0
trap '[ "$done_ok" = 1 ] || { log "backup failed: removing the partial copy"; rm -rf "$target"; }' EXIT

docker image inspect "$TOOLS" >/dev/null 2>&1 \
  || printf 'FROM alpine:3.20\nRUN apk add --no-cache sqlite rsync\n' | docker build --quiet -t "$TOOLS" - >/dev/null

log "engine database"
dc exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$target/engine.dump"
[ -s "$target/engine.dump" ] || die "the engine database dump is empty"

log "Dialo databases, recordings and workspaces"
docker run --rm \
  -v "${PROJECT}_dialo-data:/dialo" \
  -v "${PROJECT}_storage-data:/storage:ro" \
  -v "${PROJECT}_agent-workspaces:/workspaces:ro" \
  -v "$BACKUP_DIR:/b" \
  -e TS="$ts" -e PREV="$previous" -e OWNER="$(id -u):$(id -g)" \
  "$TOOLS" sh -euc '
    out=/b/daily/$TS
    mkdir -p "$out/dialo"
    for db in /dialo/*.db; do
      [ -f "$db" ] || continue
      name=$(basename "$db")
      sqlite3 "$db" ".backup $out/dialo/$name"                       # online backup: safe while Dialo runs
      [ "$(sqlite3 "$out/dialo/$name" "PRAGMA integrity_check")" = ok ] || { echo "bad copy: $name"; exit 1; }
    done
    for part in storage workspaces; do
      link=""
      [ -n "$PREV" ] && [ -d "/b/daily/$PREV/$part" ] && link="--link-dest=/b/daily/$PREV/$part"
      rsync -a --delete $link "/$part/" "$out/$part/"
    done
    chown -R "$OWNER" "$out"
  '

cp "$ENV_FILE" "$target/settings.env"
chmod 600 "$target/settings.env"
git -C "$REPO" rev-parse HEAD > "$target/commit"

if [ "$(date -u +%u)" = 7 ] && [ ! -d "$BACKUP_DIR/weekly/${ts:0:8}" ]; then
  cp -al "$target" "$BACKUP_DIR/weekly/${ts:0:8}"
  log "kept as this week's backup"
fi

prune() {
  local dir="$1" keep="$2"
  find "$dir" -mindepth 1 -maxdepth 1 -type d -printf '%f\n' | sort | head -n "-$keep" | while read -r old; do
    rm -rf "${dir:?}/$old"
  done
}
prune "$daily" "$KEEP_DAILY"
prune "$BACKUP_DIR/weekly" "$KEEP_WEEKLY"
done_ok=1                                     # the local backup is complete; keep it whatever happens next
log "backup $ts done ($(du -sh "$target" | cut -f1))"

remote="$(env_get BACKUP_REMOTE)"
if [ -n "$remote" ]; then
  log "copying off-site to $remote"
  rsync -a --delete -H -e "ssh -p 23 -o BatchMode=yes" "$BACKUP_DIR/" "$remote:$(env_get BACKUP_REMOTE_DIR)/" \
    || die "the off-site copy failed (the local backup is kept)"
fi
