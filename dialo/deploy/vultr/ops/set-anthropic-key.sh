#!/usr/bin/env bash
# Put the Anthropic API key into /opt/dialo/.env and restart Dialo. The key is typed (hidden) and never echoed
# or put on a command line.   Run as root or dialo:   /opt/dialo/ops/set-anthropic-key.sh
set -euo pipefail
. /opt/dialo/repo/dialo/deploy/hetzner/scripts/lib.sh
read -rsp "Anthropic API key (input hidden): " KEY; echo
[ -n "$KEY" ] || die "no key entered"
env_set ANTHROPIC_API_KEY "$KEY"; unset KEY
/opt/dialo/ops/up.sh >/dev/null && echo "Dialo restarted with the key. Check: Dialo > Settings > AI models > Test."
