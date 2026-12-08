#!/usr/bin/env bash
# docker compose for the whole Dialo system, with the right files and settings. Examples:
#   dc.sh ps                       what's running and healthy
#   dc.sh logs -f --tail 100 dialo  follow Dialo's log
#   dc.sh exec dialo cat /data/first-admin-code.txt   the first sign-in's setup code
#   dc.sh restart meeting-api
set -euo pipefail
. "$(dirname "$0")/lib.sh"
dc "$@"
