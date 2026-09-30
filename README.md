# household-mcp

Personal MCP server. First module: **Kroger / King Soopers** (search products, add to cart).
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

## Deploy (Phase 4, not finished)
`fly.toml` and `Dockerfile` are ready, but **endpoint auth is not implemented yet**; do not deploy publicly until it is.
