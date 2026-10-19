"""Entrypoint: builds the MCP app, registers modules, picks the transport."""
import logging
import sys

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.mcpserver import MCPServer
from starlette.requests import Request
from starlette.responses import PlainTextResponse

import config
from auth_provider import SCOPE, OwnerOAuthProvider
from modules import espn_ff, garmin, kroger

logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(asctime)s %(name)s %(levelname)s %(message)s")

MODULES = [kroger, espn_ff, garmin]
INSTRUCTIONS = (
    "Household helper. kroger_* tools search King Soopers products and add them to the user's cart. "
    "Cart adds are not orders; the user checks out in the King Soopers app. "
    "espn_* tools read ESPN fantasy football leagues (read-only). Before ANY start/sit, waiver or lineup "
    "recommendation: call espn_injury_report (and espn_player_injury for free agents), then cross-check "
    "reputable outside sources (official NFL injury report, team beat reporters, FantasyPros/ESPN/Yahoo "
    "rankings and news) with web search, and cite them. Report designation, body part and news date; "
    "no real play probability exists, so never invent percentages. Say when data is stale or unavailable. "
    "garmin_* tools read the user's Garmin Connect fitness and health data (read-only, imperial units). "
    "Start with garmin_weekly_overview, then drill in. You are not a doctor: frame health observations as "
    "trends to discuss with a professional when they look concerning."
)


def build(remote: bool = False) -> MCPServer:
    if not remote:
        mcp = MCPServer("household", instructions=INSTRUCTIONS)
    else:
        if not config.PUBLIC_URL.startswith("https://") or not config.OWNER_PASSWORD:
            raise SystemExit("Remote mode needs PUBLIC_URL (https://...) and OWNER_PASSWORD")
        provider = OwnerOAuthProvider(config.OWNER_PASSWORD, config.OAUTH_ALLOWED_REDIRECTS)
        mcp = MCPServer(
            "household",
            instructions=INSTRUCTIONS,
            auth_server_provider=provider,
            auth=AuthSettings(
                issuer_url=config.PUBLIC_URL,
                resource_server_url=f"{config.PUBLIC_URL}/mcp",
                validate_token_resource=False,
                required_scopes=[SCOPE],
                client_registration_options=ClientRegistrationOptions(
                    enabled=True, valid_scopes=[SCOPE], default_scopes=[SCOPE]),
            ),
        )
        mcp.custom_route("/login", methods=["GET"])(provider.login_get)
        mcp.custom_route("/login", methods=["POST"])(provider.login_post)

    @mcp.custom_route("/health", methods=["GET"])
    async def health(request: Request) -> PlainTextResponse:
        return PlainTextResponse("ok")

    for m in MODULES:
        m.register(mcp)
    return mcp


if __name__ == "__main__":
    if config.MCP_TRANSPORT == "stdio":
        build().run("stdio")
    else:
        build(remote=True).run("streamable-http", host=config.HOST, port=config.PORT)
