"""Least-privilege playback adapter for an authenticated MCP transport.

The transport must verify the caller independently and pass the verified
Discord ID, never a tool parameter or an unverified identity header.
"""
import asyncio
import re
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlsplit

from bot.music.control import ControlError
from bot.music.models import Track, requester_avatar_url
from bot.youtube.search import SearchError, resolve_play_query, looks_like_youtube_url
from bot.youtube.workers import search_workers

VIDEO_ID = re.compile(r"[a-zA-Z0-9_-]{11}")
HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}


def normalize_query(query: str) -> str:
    if not isinstance(query, str) or not 1 <= len(query.strip()) <= 200:
        raise ControlError("曲名またはYouTubeの動画URLを200文字以内で入力してください。")
    query = query.strip()
    if any(ord(char) < 32 for char in query):
        raise ControlError("曲名は1行で入力してください。")
    if "://" not in query and not query.startswith("//"):
        if not looks_like_youtube_url(query):
            return query
        query = "https://" + query
    try:
        url = urlsplit(query)
        if url.scheme != "https" or url.netloc != url.hostname or url.fragment:
            raise ValueError
        if url.hostname == "youtu.be":
            video_id = url.path.removeprefix("/")
        elif url.hostname in HOSTS and url.path == "/watch":
            values = parse_qs(url.query).get("v", [])
            video_id = values[0] if len(values) == 1 else ""
        else:
            video_id = ""
    except ValueError:
        video_id = ""
    if not VIDEO_ID.fullmatch(video_id):
        raise ControlError("YouTubeの単一動画URLを指定してください。")
    return f"https://www.youtube.com/watch?v={video_id}"


class MusicTools:
    """One owner, one guild, same-VC checks; does not start a server."""

    def __init__(self, bot, control, *, guild_id: int, owner_id: int, text_channel_id: int):
        if min(guild_id, owner_id, text_channel_id) <= 0:
            raise ValueError("All Discord identifiers must be explicitly configured.")
        self.bot = bot
        self.control = control
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.text_channel_id = text_channel_id
        self._lock = asyncio.Lock()

    async def _context(self, actor_id: int):
        if actor_id != self.owner_id:
            raise ControlError("この操作は許可されていません。")
        if not self.bot.is_ready():
            raise ControlError("Discordへの接続を確認できません。")
        guild = self.bot.get_guild(self.guild_id)
        if guild is None:
            raise ControlError("設定されたサーバーにBotが見つかりません。")
        try:
            member = await guild.fetch_member(actor_id)
        except Exception:
            raise ControlError("サーバーの所属を確認できませんでした。") from None
        voice_channel = self.control.authorize(guild, member, starting=True)
        return guild, member, voice_channel.id

    @asynccontextmanager
    async def _single_action(self):
        if self._lock.locked():
            raise ControlError("前の操作が処理中です。")
        async with self._lock:
            yield

    async def play(self, actor_id: int, query: str, *, expected_vc_id: int | None = None):
        """Resolve one track and queue it; do not claim audio has started."""
        async with self._single_action():
            query = normalize_query(query)
            _, _, expected_vc = await self._context(actor_id)
            if expected_vc_id is not None and expected_vc != expected_vc_id:
                raise ControlError("通話先が変わったため、もう一度リクエストしてください。")
            try:
                target = await asyncio.wait_for(
                    search_workers.run(resolve_play_query, query), timeout=35
                )
            except (TimeoutError, SearchError):
                raise ControlError("曲を確認できませんでした。URLか曲名を確認してください。") from None
            guild, member, active_vc = await self._context(actor_id)
            if active_vc != expected_vc:
                raise ControlError("検索中に通話先が変わったため、再生を見送りました。")
            channel = guild.get_channel(self.text_channel_id)
            if channel is None or not hasattr(channel, "send") or guild.me is None:
                raise ControlError("Botコマンド用のチャンネルを確認できません。")
            for subject in (member, guild.me):
                p = channel.permissions_for(subject)
                if not p.view_channel or not p.send_messages:
                    raise ControlError("Botコマンド用のチャンネルに送信できません。")
            if not channel.permissions_for(guild.me).embed_links:
                raise ControlError("Botコマンド用のチャンネルにリンクを表示できません。")
            track = Track(
                url=normalize_query(target.url),
                title=target.display_title,
                requester=member.display_name,
                requester_id=member.id,
                requester_avatar=requester_avatar_url(member),
            )
            queued = await self.control.enqueue(
                guild, member, track, channel_id=channel.id, expected_vc_id=expected_vc
            )
            return {"status": "queued" if queued == "queued" else "accepted",
                    "title": track.title, "url": track.url, "request_id": track.queue_id}

    async def status(self, actor_id: int, *, expected_vc_id: int | None = None):
        """Return the playback state and waiting track titles in the caller's VC."""
        guild, _, vc_id = await self._context(actor_id)
        if expected_vc_id is not None and vc_id != expected_vc_id:
            raise ControlError("通話先が変わったため、もう一度リクエストしてください。")
        player = self.control.manager.get_existing(guild.id)
        voice = guild.voice_client
        if player is None or voice is None or not voice.is_connected():
            return {"status": "idle", "title": None, "queue_count": 0, "queue_titles": []}
        snap = player.get_queue_snapshot()
        track = snap["current"]
        return {
            "status": player.get_playback_status(voice),
            "title": track.title if track else None,
            "queue_count": len(snap["queue"]),
            "queue_titles": [queued_track.title for queued_track in snap["queue"]],
        }
