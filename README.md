# household-mcp

Personal MCP server. Modules: **Kroger / King Soopers** (search products, add to cart) and **ESPN Fantasy Football** (read-only league, roster, standings, matchups; `espn_*` tools).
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

## Adding a module
Create `modules/<name>/__init__.py` with `register(mcp)`, prefix tool names, add it to `MODULES` in `server.py`.

## Deploy (Fly.io)
Live at `https://your-fly-app.fly.dev` (app `your-fly-app`, Dallas, 1 GB volume at `/data`).

- **Endpoint auth:** single-owner OAuth 2.1 (`auth_provider.py`). Claude registers via DCR, only
  `https://claude.ai/api/mcp/auth_callback` is an allowed redirect, and you approve on `/login` with `OWNER_PASSWORD`.
  Tokens are hashed in SQLite; refresh tokens rotate; 5 bad passwords lock login for 15 minutes.
- **Secrets** (`fly secrets set`): `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET`, `KROGER_ZIP`, `TOKEN_ENCRYPTION_KEY`, `OWNER_PASSWORD`, and for private ESPN leagues `ESPN_S2` and `SWID`.
  Non-secret config (`PUBLIC_URL`, `KROGER_REDIRECT_URI`) lives in `fly.toml`.
- **Deploy:** `fly deploy --ha=false`
- **Kroger app registration** must list both `http://localhost:8000/callback` and `https://your-fly-app.fly.dev/callback`.
- **Connect Claude:** claude.ai -> Settings -> Connectors -> Add custom connector -> `https://your-fly-app.fly.dev/mcp`, then enter the owner password.
- **First use:** set the store, then run `kroger_auth_status` and open the login link once (local and cloud keep separate tokens, preferences and history).

Run `uv run pytest` before deploying.
