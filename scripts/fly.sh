#!/usr/bin/env bash
# Run flyctl with the long-lived deploy token for this app, so it works without `fly auth login`.
# Usage: scripts/fly.sh deploy --ha=false --yes   |   scripts/fly.sh status
# The app name comes from your local (untracked) fly.toml, or FLY_APP. The token lives OUTSIDE the repo at
# ~/.fly/household-mcp-token (app-scoped; created with `fly tokens create deploy -a <app> -x 8760h`, ~1 year).
set -euo pipefail
TOKEN_FILE="${HOUSEHOLD_FLY_TOKEN_FILE:-$HOME/.fly/household-mcp-token}"
if [ ! -s "$TOKEN_FILE" ]; then
  echo "No deploy token at $TOKEN_FILE. Create one with: fly tokens create deploy -a <your-app> -x 8760h > $TOKEN_FILE" >&2
  exit 1
fi
export FLY_API_TOKEN="$(cat "$TOKEN_FILE")"
cd "$(dirname "$0")/.."
APP="${FLY_APP:-$(grep -m1 -E '^app *=' fly.toml 2>/dev/null | cut -d'"' -f2)}"
if [ -z "$APP" ]; then echo "No app name: create fly.toml from fly.example.toml or set FLY_APP." >&2; exit 1; fi
cmd="$1"; shift || true
case "$cmd" in
  deploy|status|releases|logs|ssh|ips|secrets|machine|machines|volumes) exec "$HOME/.fly/bin/flyctl.exe" "$cmd" -a "$APP" "$@" ;;
  *) exec "$HOME/.fly/bin/flyctl.exe" "$cmd" "$@" ;;
esac
