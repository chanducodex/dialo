#!/usr/bin/env bash
# (Re)start the whole system from the images already built. Run as the dialo user. Use after editing /opt/dialo/.env.
set -euo pipefail
. /opt/dialo/repo/dialo/deploy/hetzner/scripts/lib.sh
/opt/dialo/ops/engine-public-env.sh
ln -sfn "$ENV_FILE" "$COMPOSE_DIR/.env"
export DIALO_VERSION="$(cat "$STATE_DIR/dialo-version")"
cd "$DIALO_HOME"
dc up -d --no-build --pull never --remove-orphans --wait --wait-timeout 300
dc ps --format 'table {{.Name}}\t{{.Status}}'
