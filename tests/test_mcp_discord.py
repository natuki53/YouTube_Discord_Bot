import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from fastmcp.server.auth import AccessToken
from starlette.testclient import TestClient

from bot.music.mcp_discord import config_from_env, create_discord_auth, create_discord_mcp


class DiscordOAuthRouteTests(unittest.TestCase):
    def test_config_off_and_rejects_missing_allowed_guild(self):
        self.assertIsNone(config_from_env({}))
        with self.assertRaises(ValueError):
            config_from_env({"MUSIC_MCP_ENABLED": "1", "MUSIC_MCP_HOSTNAME": "music.example.test",
                             "MUSIC_MCP_GUILDS_JSON": "{}"})

    def test_oauth_registration_accepts_codex_loopback_callback(self):
        cfg = dict(hostname="music.example.test", client_id="123",
                   client_secret="test-only-not-a-real-secret", signing_key="test-only-key",
                   storage_key=Fernet.generate_key().decode())
        expected_statuses = {
            "http://127.0.0.1:51004/callback": 201,
            "http://127.0.0.1:49152/callback": 201,
            "https://chatgpt.com/connector_platform_oauth_redirect": 201,
            "https://chatgpt.com/connector/oauth/test-callback": 201,
            "http://127.0.0.1:51004/other": 400,
            "https://example.test/callback": 400,
        }
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as path:
            auth = create_discord_auth(cfg, Path(path))
            server = create_discord_mcp(None, None, {}, auth)
            with TestClient(server.http_app(path="/mcp", stateless_http=True, json_response=True),
                            base_url="https://music.example.test") as client:
                for redirect, status in expected_statuses.items():
                    with self.subTest(redirect=redirect):
                        response = client.post("/register", json={
                            "client_name": "Codex test",
                            "redirect_uris": [redirect],
                            "grant_types": ["authorization_code", "refresh_token"],
                            "response_types": ["code"],
                            "token_endpoint_auth_method": "none",
                        })
                        self.assertEqual(response.status_code, status)

    def test_oauth_discovery_and_member_identity_at_tool_entry(self):
        host = "https://music.example.test"
        cfg = dict(hostname="music.example.test", client_id="123",
                   client_secret="test-only-not-a-real-secret", signing_key="test-only-key",
                   storage_key=Fernet.generate_key().decode())
        first = Obj(unavailable=False, voice_channels=[Obj(id=11, voice_states={42: True})])
        second = Obj(unavailable=False, voice_channels=[Obj(id=21, voice_states={43: True})])
        bot = Obj(is_ready=lambda: True, get_guild={1: first, 2: second}.get)

        async def token_for(value):
            identities = {"fixture-1": "42", "fixture-2": "43", "fixture-3": "44"}
            if value in identities:
                return AccessToken(token=value, client_id="fixture", scopes=["identify"],
                                   subject=identities[value])
            return None

        async def play(tool, actor, query, *, expected_vc_id):
            return {"actor": actor, "guild": tool.guild_id, "vc": expected_vc_id}

        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as path:
            auth = create_discord_auth(cfg, Path(path))
            with patch.object(auth, "load_access_token", new=AsyncMock(side_effect=token_for)):
                server = create_discord_mcp(bot, None, {1: 10, 2: 20}, auth)
                with TestClient(server.http_app(path="/mcp", stateless_http=True, json_response=True),
                                base_url=host) as client:
                    metadata = client.get("/.well-known/oauth-authorization-server")
                    self.assertEqual(metadata.status_code, 200, metadata.text)
                    self.assertIn("S256", metadata.json()["code_challenge_methods_supported"])
                    self.assertIn("registration_endpoint", metadata.json())
                    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "music_play", "arguments": {"query": "synthetic"}}}
                    headers = {"Accept": "application/json, text/event-stream"}
                    denied = client.post("/mcp", json=req, headers=headers)
                    self.assertEqual(denied.status_code, 401, denied.text)
                    self.assertIn("resource_metadata=", denied.headers["www-authenticate"])
                    with patch("bot.music.mcp_discord.MusicTools.play", new=play):
                        for bearer, actor, guild, vc in (("fixture-1", 42, 1, 11),
                                                       ("fixture-2", 43, 2, 21)):
                            headers["Authorization"] = "Bearer " + bearer
                            r = client.post("/mcp", json=req, headers=headers)
                            self.assertEqual(r.status_code, 200, r.text)
                            self.assertEqual(r.json()["result"]["structuredContent"],
                                             {"actor": actor, "guild": guild, "vc": vc})
                        headers["Authorization"] = "Bearer fixture-3"
                        r = client.post("/mcp", json=req, headers=headers)
                        self.assertTrue(r.json()["result"]["isError"], r.text)
