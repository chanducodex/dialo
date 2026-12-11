#!/usr/bin/env bash
# Update Dialo and the engine to the newest commit of branch dialo (or a given commit/tag), keeping this server's
# local changes (the workspace endpoints, the wide-video notetaker files, and the lib.sh/backup.sh overrides).
# Takes a backup first, rebuilds, restarts, and prints the health of every container. Run as the dialo user.
set -euo pipefail
. /opt/dialo/repo/dialo/deploy/hetzner/scripts/lib.sh
cd /opt/dialo
REF="${1:-origin/dialo}"
exec 9>"$STATE_DIR/deploy.lock"; flock -n 9 || die "another deploy is running"
"$HETZNER/scripts/backup.sh"
git -C "$REPO" stash push --include-untracked --quiet -m "server-overlay $(date -u +%FT%TZ)"
git -C "$REPO" fetch --quiet origin
git -C "$REPO" checkout --quiet --detach "$REF"
git -C "$REPO" stash pop --quiet || die "the server's local changes no longer apply cleanly to $REF: fix by hand (git -C $REPO stash list / status)"
/opt/dialo/ops/build.sh
/opt/dialo/ops/up.sh
