#!/usr/bin/env bash
# Blocks commits that contain credentials. Installed as .git/hooks/pre-commit by scripts/install_hooks.sh.
# Checks the STAGED changes only; never prints secret values, just what matched and where.
#   1. forbidden file names (env files, databases, token/key files)
#   2. credential-shaped patterns (private keys, Fly/GitHub/AWS/Slack tokens, JWTs, Fernet keys)
#   3. the actual secret values currently in your local .env / data / token files, if they appear anywhere
set -uo pipefail
cd "$(git rev-parse --show-toplevel)"
fail=0
bad() { echo "BLOCKED: $1" >&2; fail=1; }

# 1. file names
while IFS= read -r f; do
  case "$f" in
    .env.example) ;;
    .env|.env.*|*.db|*.db-*|*.sqlite*|*.enc|*.pem|*.key|*.p12|*.pfx|*garmin_tokens*|*owner_password*|*.token|*-token|*_token|data/*|.claude/*)
      bad "sensitive file staged: $f" ;;
  esac
done < <(git diff --cached --name-only --diff-filter=ACM)

# 2. patterns in added lines
added="$(git diff --cached -U0 --diff-filter=ACM | grep -E '^\+' | grep -vE '^\+\+\+' || true)"
check() { if printf '%s\n' "$added" | grep -qE "$2"; then bad "$1 found in staged changes"; fi; }
check "private key"            'BEGIN (RSA |EC |OPENSSH |PGP |DSA )?PRIVATE KE[Y]'
check "Fly.io token"           'Fly[V]1 |fm[2]_[A-Za-z0-9+/=_-]{20,}|fo[1]_[A-Za-z0-9_-]{20,}'
check "GitHub token"           'gh[p]_[A-Za-z0-9]{20,}|gh[o]_[A-Za-z0-9]{20,}|github_pa[t]_[A-Za-z0-9_]{20,}'
check "AWS access key"         'AKI[A][0-9A-Z]{16}'
check "Slack token"            'xo[x][baprs]-[A-Za-z0-9-]{10,}'
check "JWT"                    'eyJ[A-Za-z0-9_-]{15,}\.eyJ[A-Za-z0-9_-]{10,}\.'
check "Fernet/base64 key"      '(^|[^A-Za-z0-9_-])[A-Za-z0-9_-]{43}=($|[^A-Za-z0-9])'
check "Bearer/Basic credential" '(Bearer|Basic) [A-Za-z0-9._+/=-]{20,}'

# 3. known real secret values
vals="$(mktemp)"; trap 'rm -f "$vals"' EXIT
{
  [ -f .env ] && grep -E '^[A-Z0-9_]+=.{8,}' .env | sed -E 's/^[A-Z0-9_]+=//; s/^"//; s/"$//'
  [ -f data/owner_password.txt ] && cat data/owner_password.txt
  [ -f "$HOME/.fly/household-mcp-token" ] && cat "$HOME/.fly/household-mcp-token"
  [ -f data/.token.key ] && cat data/.token.key
} 2>/dev/null | grep -vE '^(https?://localhost|America/|stdio$|http$|0\.0\.0\.0$|\./data$)' | sed '/^$/d' > "$vals"
if [ -s "$vals" ] && printf '%s\n' "$added" | grep -qF -f "$vals"; then bad "a real secret value from your .env/data/token files is in the staged changes"; fi

if [ "$fail" -ne 0 ]; then
  echo "Commit aborted. Remove the secret (and rotate it if it was ever pushed). Bypass is deliberately not documented." >&2
  exit 1
fi
