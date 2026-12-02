#!/usr/bin/env bash
# Installs the secret-scanning pre-commit hook. Run once per clone: bash scripts/install_hooks.sh
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
cat > .git/hooks/pre-commit <<'HOOK'
#!/usr/bin/env bash
exec bash "$(git rev-parse --show-toplevel)/scripts/check_secrets.sh"
HOOK
chmod +x .git/hooks/pre-commit scripts/check_secrets.sh
echo "pre-commit secret check installed"
