#!/usr/bin/env bash
# Run flyctl with the long-lived deploy token for this app, so it works without `fly auth login`.
# Usage: scripts/fly.sh deploy --ha=false --yes   |   scripts/fly.sh status -a your-fly-app
# The token lives OUTSIDE the repo at ~/.fly/household-mcp-token (app-scoped; created with
# `fly tokens create deploy -a your-fly-app -x 8760h`, so it expires ~1 year after creation).
set -euo pipefail
TOKEN_FILE="${HOUSEHOLD_FLY_TOKEN_FILE:-$HOME/.fly/household-mcp-token}"
if [ ! -s "$TOKEN_FILE" ]; then
  echo "No deploy token at $TOKEN_FILE. Create one with: fly tokens create deploy -a your-fly-app -x 8760h > $TOKEN_FILE" >&2
  exit 1
fi
export FLY_API_TOKEN="$(cat "$TOKEN_FILE")"
cmd="$1"; shift || true
case "$cmd" in
  deploy|status|releases|logs|ssh|ips|secrets|machine|machines|volumes) exec "$HOME/.fly/bin/flyctl.exe" "$cmd" -a your-fly-app "$@" ;;
  *) exec "$HOME/.fly/bin/flyctl.exe" "$cmd" "$@" ;;
esac
