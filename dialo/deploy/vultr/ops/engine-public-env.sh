#!/usr/bin/env bash
# The two non-secret engine settings Dialo's System health page shows, split out of the secret .env.
. /opt/dialo/repo/dialo/deploy/hetzner/scripts/lib.sh
printf 'BROWSER_IMAGE=%s\n' "$(env_get BROWSER_IMAGE)" > /opt/dialo/overlay/engine-public.env
chmod 644 /opt/dialo/overlay/engine-public.env
