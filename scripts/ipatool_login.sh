#!/usr/bin/env bash
# One-time (and after expiry) Apple ID login for ipatool on islab120.
# Run it yourself in an interactive SSH session:  ~/Projects/Mobile-APP-Crawler-Leon/scripts/ipatool_login.sh
# The password is typed here and goes straight to ipatool; it is never written to disk.
# ipatool stores only the session token, in its keychain encrypted with IPATOOL_KEYCHAIN_PASS (.env).
set -euo pipefail
cd "$(dirname "$0")/.."

IPATOOL="${IPATOOL_BIN:-$HOME/.local/bin/ipatool}"
# Over SSH gnome-keyring has no unlocked collection ("Object does not exist at path /").
# Hiding D-Bus makes ipatool fall back to its encrypted file keyring in ~/.ipatool.
export DBUS_SESSION_BUS_ADDRESS="disabled:"
PASS="$(grep -E '^IPATOOL_KEYCHAIN_PASS=' .env | head -1 | cut -d= -f2-)"
if [ -z "$PASS" ]; then
  echo "IPATOOL_KEYCHAIN_PASS is missing from .env" >&2
  exit 1
fi

read -r -p "Apple ID (email): " APPLE_ID
read -r -s -p "Apple ID password: " APPLE_PW; echo
read -r -p "2FA code (leave empty if Apple asks for it after this step): " CODE

ARGS=(auth login -e "$APPLE_ID" -p "$APPLE_PW" --keychain-passphrase "$PASS")
if [ -n "$CODE" ]; then
  ARGS+=(--auth-code "$CODE")
fi
"$IPATOOL" "${ARGS[@]}"
unset APPLE_PW

echo
echo "== Check =="
"$IPATOOL" auth info --keychain-passphrase "$PASS" --non-interactive
