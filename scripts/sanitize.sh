#!/usr/bin/env bash
# Redacts secrets from exported device configs before they are committed.
# Usage: bash scripts/sanitize.sh [folder]   (default: configs)
#
# Generic patterns cover Cisco and FortiGate secrets. Your own literal values
# (VPN PSK, SNMP community, etc.) go in scripts/secrets.local, one per line.
# That file is git-ignored, so the real secrets never reach the repository.

set -euo pipefail

dir="${1:-configs}"
secrets="$(dirname "$0")/secrets.local"

find "$dir" -type f ! -name '.gitkeep' -print0 | while IFS= read -r -d '' f; do
  sed -E -i \
    -e 's/(snmp-server community )[^ ]+/\1<REDACTED>/' \
    -e 's/(enable (secret|password)( [0-9]+)? ).*/\1<REDACTED>/' \
    -e 's/^(username [^ ]+ .*(secret|password)( [0-9]+)? ).*/\1<REDACTED>/' \
    -e 's/^( password( [0-9]+)? ).*/\1<REDACTED>/' \
    -e 's/((crypto isakmp key|pre-shared-key|key-string) ).*/\1<REDACTED>/' \
    -e 's/(set (psksecret|password|passwd|secret|private-key|token) ).*/\1<REDACTED>/' \
    -e 's/(ENC )[^ "]+/\1<REDACTED>/g' \
    -e 's/(ip ospf authentication-key( [0-9]+)? ).*/\1<REDACTED>/' \
    -e 's/(message-digest-key [0-9]+ md5( [0-9]+)? ).*/\1<REDACTED>/' \
    -e 's/^( *standby [0-9]+ authentication )(text )?[^ ]+$/\1\2<REDACTED>/' \
    -e 's/(ntp authentication-key [0-9]+ md5 )[^ ]+/\1<REDACTED>/' \
    -e 's/^(snmp-server user [^ ]+ [^ ]+ v3).*/\1 <REDACTED>/' \
    -e 's/^((DBPassword|TLSPSK)=).*/\1<REDACTED>/' \
    "$f"

  # FortiGate SNMP community names are a plain "set name" inside their own section
  awk '
    /^config system snmp community/ { snmp = 1 }
    snmp && /^end$/ { snmp = 0 }
    { if (snmp && $1 == "set" && $2 == "name") sub(/set name .*/, "set name \"<REDACTED>\""); print }
  ' "$f" > "$f.tmp" && mv "$f.tmp" "$f"

  if [[ -f "$secrets" ]]; then
    while IFS= read -r s || [[ -n "$s" ]]; do
      s="${s%$'\r'}"   # secrets.local may have Windows line endings
      [[ -z "$s" ]] && continue
      esc=$(printf '%s' "$s" | sed -e 's/[]\/$*.^[]/\\&/g')
      sed -i "s/${esc}/<REDACTED>/g" "$f"
    done < "$secrets"
  fi

  echo "sanitized: $f"
done

if [[ -f "$secrets" ]]; then
  # list file names only, so the secret itself is never printed
  if grep -rlF -f <(tr -d '\r' < "$secrets" | grep -v '^$') "$dir"; then
    echo "WARNING: a secret from secrets.local is still present in the file(s) listed above"
    exit 1
  fi
fi
echo "OK: no known secrets left in $dir"
