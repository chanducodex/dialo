#!/usr/bin/env bash
# Put one secret into a root-only env file without it touching shell history, argv, or logs.
#
#   sudo ./scripts/set-secret.sh DEEPGRAM_API_KEY            # prompts silently (nothing is echoed)
#   sudo ./scripts/set-secret.sh STT_ADAPTER_TOKEN /path/.env
#
# The value is read from the terminal with `read -s`: it is never an argument (so not in `ps` or history) and
# is never printed. An existing line for the same name is replaced; other lines are kept; the file's owner and
# mode are preserved, and a new file is created 600. Do NOT pipe the key in (`echo KEY | ...`): that is typed in
# your shell and lands in history.
set -euo pipefail

name="${1:-}"
file="${2:-/opt/dialo/.env}"

if [[ ! "$name" =~ ^[A-Z][A-Z0-9_]*$ ]]; then
  echo "usage: set-secret.sh NAME [env-file]   (NAME like DEEPGRAM_API_KEY)" >&2
  exit 2
fi

IFS= read -rsp "Value for $name (hidden): " value
echo
if [[ -z "$value" || "$value" =~ [[:space:]\"\'\\\$\`] ]]; then
  echo "Refusing: the value is empty or contains whitespace or one of  \" ' \\ \$ \`  (keys never do)." >&2
  exit 1
fi

umask 077
touch "$file"
tmp="$(mktemp "${file}.XXXXXX")"
trap 'rm -f "$tmp"' EXIT
# Keep everything except the old line for this name, then append the new one (printf is a builtin: no argv).
grep -v "^${name}=" "$file" > "$tmp" || true
printf '%s=%s\n' "$name" "$value" >> "$tmp"
chown --reference="$file" "$tmp" 2>/dev/null || true
chmod --reference="$file" "$tmp" 2>/dev/null || chmod 600 "$tmp"
mv "$tmp" "$file"
trap - EXIT
unset value

mode="$(stat -c %a "$file" 2>/dev/null || echo '?')"
echo "Saved $name in $file (mode $mode, owner $(stat -c %U "$file" 2>/dev/null || echo '?'))."
case "$mode" in 600|400) ;; *) echo "Warning: $file is readable by more than its owner; run: chmod 600 $file" >&2 ;; esac
