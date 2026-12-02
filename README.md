# household-mcp

Personal MCP server. Modules: **Kroger / King Soopers** (search products, add to cart) **ESPN Fantasy Football** (read-only league, roster, standings, matchups; `espn_*` tools) and **Garmin Connect** (read-only fitness and health data; `garmin_*` tools).
Adds go to the cart only; checkout happens in the King Soopers app. The public API can't read the cart or orders.

## Local setup
1. Register an app at developer.kroger.com, redirect URI `http://localhost:8000/callback`.
2. `cp .env.example .env` and fill in client ID/secret.
3. `uv sync` then `uv run pytest`
4. Inspect: `npx @modelcontextprotocol/inspector uv run python server.py`
5. Claude Desktop config (`claude_desktop_config.json`):
```json
{"mcpServers": {"household": {"command": "uv",
  "args": ["--directory", "<path to your household-mcp folder>", "run", "python", "server.py"]}}}
```
6. In Claude: "set my store from zip 80xxx", then "find chicken thighs". For cart adds, ask Claude to check `kroger_auth_status` and open the login link once.

## Garmin Connect
Uses the unofficial `garminconnect` library (Garmin's mobile SSO flow; `garth` is deprecated and no longer logs in).
Tools: `garmin_weekly_overview` (main one), `garmin_recent_activities`, `garmin_activity_detail`, `garmin_daily_summary`,
`garmin_sleep`, `garmin_hrv`, `garmin_training_status`, `garmin_body_composition`, `garmin_auth_status`. Imperial units,
weeks are Mon-Sun in `GARMIN_TZ` (default America/Denver).

- **Garmin tokens:** run `uv run python scripts/garmin_login.py` once locally (prompts for an MFA code if Garmin asks).
  It writes `data/garmin/garmin_tokens.json` (gitignored). The access token auto-refreshes and the refresh token is
  written back to that file, so the server normally never sends your password.
- **Politeness:** at most 1 request/second, 15-minute response cache (6 h for date ranges entirely in the past), a
  429 pauses all Garmin calls for 15 minutes, and a failed login waits 30 minutes before retrying.
- **If tools say the session expired:** re-run the login script and re-upload the token file (below).

## Adding a module
Create `modules/<name>/__init__.py` with `register(mcp)`, prefix tool names, add it to `MODULES` in `server.py`.

## Deploy (Fly.io)
Live at `https://your-fly-app.fly.dev` (app `your-fly-app`, Dallas, 1 GB volume at `/data`).

- **Endpoint auth:** single-owner OAuth 2.1 (`auth_provider.py`). Claude registers via DCR, only
  `https://claude.ai/api/mcp/auth_callback` is an allowed redirect, and you approve on `/login` with `OWNER_PASSWORD`.
  Tokens are hashed in SQLite; refresh tokens rotate; 5 bad passwords lock login for 15 minutes.
- **Secrets** (`fly secrets set`): `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET`, `KROGER_ZIP`, `TOKEN_ENCRYPTION_KEY`, `OWNER_PASSWORD`, for private ESPN leagues `ESPN_S2` and `SWID`, and optionally `GARMIN_EMAIL` / `GARMIN_PASSWORD` (fallback login only).
  Non-secret config (`PUBLIC_URL`, `KROGER_REDIRECT_URI`) lives in `fly.toml`.
- **Deploy:** `fly deploy --ha=false`
- **Kroger app registration** must list both `http://localhost:8000/callback` and `https://your-fly-app.fly.dev/callback`.
- **Connect Claude:** claude.ai -> Settings -> Connectors -> Add custom connector -> `https://your-fly-app.fly.dev/mcp`, then enter the owner password.
- **First use:** set the store, then run `kroger_auth_status` and open the login link once (local and cloud keep separate tokens, preferences and history).
- **Garmin tokens on Fly:** the server reads `/data/garmin/garmin_tokens.json`. Upload the file from your local login:
  wake the machine first (it auto-stops when idle, and ssh needs it running) with `curl.exe https://your-fly-app.fly.dev/health` (on Windows PowerShell plain `curl` is `Invoke-WebRequest`),
  then `fly ssh console -C "mkdir -p /data/garmin"`, then `fly ssh sftp shell` and
  `put data/garmin/garmin_tokens.json /data/garmin/garmin_tokens.json`. Log in from your own computer rather than
  letting Fly do it: Garmin is much more likely to rate-limit or challenge logins from datacenter IPs.

Run `uv run pytest` before deploying.

## Kroger firewall note
Kroger's firewall (Akamai) 403s `/products` from Fly's shared egress IPs (IPv6 first, later the shared IPv4 too).
The app has a dedicated egress IP (`fly ips allocate-egress -a your-fly-app -r dfw`, ~$3.50/mo) and Kroger clients
are forced to IPv4. If searches 403 again: probe from the machine with `fly ssh console`, and compare with a local run.

## Cart safety rails (stage -> review -> commit)
Nothing reaches the King Soopers cart directly. `kroger_stage_list` builds a draft basket (no cart changes) with estimated
weights/costs and warnings; the user reviews it; `kroger_commit_basket` adds exactly the approved basket
(fingerprint + approved total must match, prices/stock are re-checked first, and a basket can never be added twice).

- **Checks per line:** by-weight items (priced per lb, weighed by the store; `unit="lb"` for weights), high quantity,
  high line/basket total, price spike vs last time, duplicates (recent un-cleared adds or same product twice), product
  that doesn't match the request, out of stock, never-add list. Block-level warnings need an explicit acknowledgement;
  out-of-stock / not-found / blocklisted lines must be fixed or removed.
- **Ledger:** `kroger_cart_ledger` = what we added since the last checkout (estimate). After checkout run
  `kroger_reconcile_receipt` with the receipt: it reports removed/extra items and teaches the server real by-weight sizes.
- **Limits** are code defaults overridden by `KROGER_RULES` (JSON) and `KROGER_BLOCKLIST` (comma-separated) in `fly.toml`
  `[env]`. They are deliberately not editable through MCP tools. `kroger_get_rules` shows them.
- `kroger_add_to_cart` / `kroger_add_list` were removed so nothing bypasses the checks.
- The server can't prove a human approved: it forces the real numbers into the commit call. Claude is instructed (server
  instructions) to show every line and warning first.

## Fly deploy token (no more `fly auth login`)
`scripts/fly.sh` runs flyctl with an app-scoped deploy token kept OUTSIDE the repo at `~/.fly/household-mcp-token`
(file permissions limited to the owner). It can deploy, restart, read status/logs/IPs and SSH into `your-fly-app`
and nothing else. Created with a 1-year lifetime (Dec 2026); renew with
`fly auth login` then `fly tokens create deploy -a your-fly-app -x 8760h > ~/.fly/household-mcp-token`.
Usage: `bash scripts/fly.sh deploy --ha=false --yes`, `bash scripts/fly.sh status`, `bash scripts/fly.sh logs --no-tail`.

## Source control
Private GitHub repo: https://github.com/davwalker95/household-mcp (branch `master`). Keep it private: it identifies
the deployment (Fly app name/URL, store). No secrets are tracked; `scripts/check_secrets.sh` runs as a pre-commit hook
(install on a new clone with `bash scripts/install_hooks.sh`). Never bypass it with `--no-verify`. If a secret is ever
pushed, rotate it first (Kroger secret, Fly token, owner password), then clean the history.
