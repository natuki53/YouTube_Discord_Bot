import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from bot.music.control import ControlError
from bot.music.mcp_tools import MusicTools, normalize_query


class MusicToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        perms = NS(view_channel=True, send_messages=True, embed_links=True)
        text = NS(id=3, send=AsyncMock(), permissions_for=Mock(return_value=perms))
        self.member = NS(id=2, display_name="Owner", display_avatar=None)
        self.guild = NS(id=1, me=object(), fetch_member=AsyncMock(return_value=self.member),
                        get_channel=Mock(return_value=text), voice_client=None)
        self.bot = NS(is_ready=Mock(return_value=True), get_guild=Mock(return_value=self.guild))
        self.control = NS(authorize=Mock(return_value=NS(id=4)), enqueue=AsyncMock(return_value="queued"),
                          manager=NS(get_existing=Mock(return_value=None)))
        self.tools = MusicTools(self.bot, self.control, guild_id=1, owner_id=2, text_channel_id=3)

    def test_query_normalizes_single_video_only(self):
        self.assertEqual(normalize_query("https://youtu.be/Wgw6tJ8yz9M?list=ignore"),
                         "https://www.youtube.com/watch?v=Wgw6tJ8yz9M")
        self.assertEqual(normalize_query(" JAWNY Honeypie "), "JAWNY Honeypie")
        for invalid in ["", "https://example.org/", "https://youtube.com/playlist?list=foo",
                        "https://www.youtube.com@127.0.0.1/watch?v=Wgw6tJ8yz9M", "//example.org"]:
            with self.subTest(invalid=invalid), self.assertRaises(ControlError):
                normalize_query(invalid)

    async def test_foreign_caller_cannot_resolve_or_read(self):
        with patch("bot.music.mcp_tools.search_workers.run", new_callable=AsyncMock) as search:
            with self.assertRaises(ControlError):
                await self.tools.play(999, "a song")
            with self.assertRaises(ControlError):
                await self.tools.status(999)
            search.assert_not_called()
        self.guild.fetch_member.assert_not_called()
        self.control.enqueue.assert_not_called()

    async def test_not_in_voice_does_not_resolve(self):
        self.control.authorize.side_effect = ControlError("not in voice")
        with patch("bot.music.mcp_tools.search_workers.run", new_callable=AsyncMock) as search:
            with self.assertRaises(ControlError):
                await self.tools.play(2, "a song")
            search.assert_not_called()
        self.control.enqueue.assert_not_called()

    async def test_vc_switch_during_resolution_does_not_enqueue(self):
        self.control.authorize.side_effect = [NS(id=4), NS(id=9)]
        with patch("bot.music.mcp_tools.search_workers.run", new_callable=AsyncMock):
            with self.assertRaises(ControlError):
                await self.tools.play(2, "a song")
        self.control.enqueue.assert_not_called()

    async def test_play_uses_configured_target_and_reports_queued(self):
        with patch("bot.music.mcp_tools.search_workers.run", new_callable=AsyncMock,
                   return_value=NS(url="https://youtu.be/Wgw6tJ8yz9M", display_title="Honeypie")):
            result = await self.tools.play(2, "a song")
        self.assertEqual(self.guild.fetch_member.await_count, 2)
        args, kwargs = self.control.enqueue.await_args
        self.assertIs(args[0], self.guild)
        self.assertIs(args[1], self.member)
        self.assertEqual(kwargs, {"channel_id": 3, "expected_vc_id": 4})
        self.assertEqual(result["status"], "queued")
        self.assertEqual(result["title"], "Honeypie")
        self.assertEqual(result["request_id"], args[2].queue_id)

    async def test_status_does_not_create_player(self):
        self.assertEqual(await self.tools.status(2),
                         {"status": "idle", "title": None, "queue_count": 0, "queue_titles": []})
        self.control.manager.get_existing.assert_called_once_with(1)

    async def test_status_returns_waiting_tracks_in_order(self):
        self.guild.voice_client = NS(is_connected=lambda: True)
        self.control.manager.get_existing.return_value = NS(
            get_queue_snapshot=lambda: {
                "current": NS(title="Playing"),
                "queue": [NS(title="First"), NS(title="Second")],
            },
            get_playback_status=lambda voice: "paused",
        )
        self.assertEqual(await self.tools.status(2, expected_vc_id=4), {
            "status": "paused", "title": "Playing", "queue_count": 2,
            "queue_titles": ["First", "Second"],
        })

    async def test_status_skips_disconnected_players(self):
        player = Mock()
        self.guild.voice_client = NS(is_connected=lambda: False)
        self.control.manager.get_existing.return_value = player
        self.assertEqual(await self.tools.status(2, expected_vc_id=4),
                         {"status": "idle", "title": None, "queue_count": 0, "queue_titles": []})
        player.get_queue_snapshot.assert_not_called()
