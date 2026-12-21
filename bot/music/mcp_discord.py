"""Production MCP listener: Discord OAuth via FastMCP, no email allowlist."""
import asyncio
import json
import logging
import re
from contextlib import contextmanager
from pathlib import Path

from .control import ControlError
from .mcp_member import member_call
from .mcp_tools import MusicTools

LOG = logging.getLogger(__name__)


def config_from_env(env):
    if env.get("MUSIC_MCP_ENABLED") != "1":
        return None

    def required(name):
        value = env.get(name, "").strip()
        if not value:
            raise ValueError(f"Missing {name}")
        return value

    hostname = required("MUSIC_MCP_HOSTNAME").lower()
    if not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", hostname):
        raise ValueError("Invalid music MCP hostname")
    mappings = json.loads(required("MUSIC_MCP_GUILDS_JSON"))
    if not isinstance(mappings, dict) or not 1 <= len(mappings) <= 100:
        raise ValueError("At least one and at most 100 guilds must be allowed")
    if any(not re.fullmatch(r"[1-9][0-9]{0,19}", item)
           for guild, channel in mappings.items() for item in (guild, str(channel))):
        raise ValueError("Invalid guild or text-channel ID")
    return {
        "hostname": hostname,
        "guilds": {int(guild): int(channel) for guild, channel in mappings.items()},
        "client_id": required("DISCORD_CLIENT_ID"),
        "client_secret": required("DISCORD_CLIENT_SECRET"),
        "signing_key": required("MUSIC_MCP_SIGNING_KEY"),
        "storage_key": required("MUSIC_MCP_STORAGE_KEY"),
    }


def create_discord_auth(config, storage_path):
    from cryptography.fernet import Fernet
    from fastmcp.server.auth.providers.discord import DiscordProvider
    from key_value.aio.stores.disk import DiskStore
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper

    return DiscordProvider(
        client_id=config["client_id"],
        client_secret=config["client_secret"],
        base_url="https://" + config["hostname"],
        required_scopes=["identify"],
        forward_resource=False,
        enable_cimd=False,
        allowed_client_redirect_uris=[
            "https://chatgpt.com/connector/oauth/*",
            "https://chatgpt.com/connector_platform_oauth_redirect",
            "http://127.0.0.1:*/callback",
        ],
        jwt_signing_key=config["signing_key"],
        client_storage=FernetEncryptionWrapper(
            key_value=DiskStore(directory=storage_path),
            fernet=Fernet(config["storage_key"].encode("ascii")),
        ),
    )


def create_discord_mcp(bot, control, guild_channels, auth):
    from fastmcp import FastMCP
    from fastmcp.exceptions import ToolError
    from fastmcp.server.dependencies import get_access_token
    from mcp.types import ToolAnnotations

    server = FastMCP("Discord Music Room", auth=auth)
    searches = {guild: asyncio.Lock() for guild in guild_channels}

    def context():
        token = get_access_token()
        subject = token.subject if token else None
        actor, guild, text_channel, expected_vc = member_call(bot, guild_channels, subject)
        tools = MusicTools(bot, control, owner_id=actor, guild_id=guild,
                           text_channel_id=text_channel)
        return tools, actor, guild, expected_vc

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False,
                                            idempotentHint=False, openWorldHint=True))
    async def music_play(query: str) -> dict:
        """Queue one YouTube track in your current allowed Discord call, only when explicitly requested. Accepted is not playing."""
        try:
            tools, actor, guild, expected_vc = context()
            lock = searches[guild]
            if lock.locked():
                raise ControlError("前の再生リクエストが処理中です。")
            async with lock:
                return await tools.play(actor, query, expected_vc_id=expected_vc)
        except ControlError as exc:
            raise ToolError(str(exc)) from None

    @server.tool(annotations=ToolAnnotations(readOnlyHint=True, openWorldHint=False))
    async def music_status() -> dict:
        """Read playback status and waiting track titles in order from your current allowed Discord call."""
        try:
            tools, actor, _, expected_vc = context()
            return await tools.status(actor, expected_vc_id=expected_vc)
        except ControlError as exc:
            raise ToolError(str(exc)) from None

    return server


class MusicMcpListener:
    async def start(self, bot, control, config):
        import uvicorn
        from starlette.middleware.trustedhost import TrustedHostMiddleware

        class EmbeddedServer(uvicorn.Server):
            @contextmanager
            def capture_signals(self):
                yield

        storage = Path("/app/data/music-mcp-oauth")
        storage.mkdir(mode=0o700, exist_ok=True)
        auth = create_discord_auth(config, storage)
        mcp = create_discord_mcp(bot, control, config["guilds"], auth)
        app = TrustedHostMiddleware(
            mcp.http_app(path="/mcp", stateless_http=True, json_response=True, max_request_body_size=16384),
            allowed_hosts=[config["hostname"]],
            www_redirect=False,
        )
        self.server = EmbeddedServer(uvicorn.Config(
            app, host="0.0.0.0", port=8091, access_log=False, proxy_headers=False,
            lifespan="on", timeout_graceful_shutdown=5))

        async def serve():
            try:
                await self.server.serve()
            except (SystemExit, Exception):
                LOG.error("Music MCP listener failed to start or stopped")

        self.task = asyncio.create_task(serve(), name="music-mcp-listener")

    async def close(self):
        self.server.should_exit = True
        try:
            await asyncio.wait_for(self.task, timeout=8)
        except TimeoutError:
            LOG.warning("Music MCP listener shutdown timed out")
