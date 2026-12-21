"""
YouTube Discord Bot - メインエントリーポイント
"""

import asyncio
import logging
import os
import time
from pathlib import Path

import aiohttp
import discord

from bot.utils.encoding import setup_encoding

setup_encoding()

from bot.commands import (
    setup_download_commands,
    setup_general_commands,
    setup_music_commands,
)
from bot.config.discord_config import create_bot_instance, setup_bot_activity
from bot.config.settings import DISCORD_TOKEN, get_settings, validate_settings
from bot.music import PlayerManager
from bot.music.control import MusicControl
from bot.utils.download_cleanup import cleanup_stale_tmp, ensure_tmp_dir
from bot.utils.file_utils import force_kill_ffmpeg_processes
from bot.youtube.download_service import DownloadService
from bot.youtube.file_downloader import FileDownloader
from bot_status import BotStatusReporter

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

RETRYABLE_DISCORD_ERRORS = (
    aiohttp.ClientConnectionError,
    asyncio.TimeoutError,
    discord.GatewayNotFound,
)


def _discord_retry_wait_seconds(retry_count: int) -> int:
    return min(60, 5 * (2 ** min(max(retry_count - 1, 0), 4)))


async def _monitor_event_loop():
    loop = asyncio.get_running_loop()
    while True:
        deadline = loop.time() + 1
        await asyncio.sleep(1)
        delay = loop.time() - deadline
        if delay >= 0.5:
            logger.warning("Discord event loop delayed by %.3fs", delay)


class YouTubeBotMain:
    """メインボットクラス"""

    def __init__(self):
        validate_settings()
        self.settings = get_settings()

        self.bot = create_bot_instance(self.settings["BOT_PREFIX"])
        self.status_reporter = BotStatusReporter(
            bot_id="youtube",
            discord_connected=lambda: self.bot.is_ready() and not self.bot.is_closed(),
            gateway_latency_ms=lambda: self.bot.latency * 1_000,
        )
        self.player_manager = PlayerManager(
            self.bot, default_volume=self.settings["DEFAULT_VOLUME"]
        )
        self.music_control = MusicControl(self.player_manager)
        self.web_server = None
        self.music_mcp = None
        self._loop_monitor = None
        self.bot.setup_hook = self._setup
        original_close = self.bot.close

        async def close():
            try:
                if self._loop_monitor is not None:
                    self._loop_monitor.cancel()
                    await asyncio.gather(self._loop_monitor, return_exceptions=True)
                if self.music_mcp:
                    await self.music_mcp.close()
                if self.web_server:
                    await self.web_server.close()
            finally:
                await original_close()

        self.bot.close = close

        ensure_tmp_dir(self.settings["DOWNLOAD_TMP_DIR"])
        self.download_semaphore = asyncio.Semaphore(
            self.settings["MAX_CONCURRENT_DOWNLOADS"]
        )
        self._ready_lock = asyncio.Lock()
        self._ready_initialized = False
        file_downloader = FileDownloader(
            tmp_dir=self.settings["DOWNLOAD_TMP_DIR"],
            max_file_size_mb=self.settings["MAX_FILE_SIZE"],
            mp3_bitrate_default=self.settings["MP3_BITRATE_DEFAULT"],
            mp3_bitrate_long=self.settings["MP3_BITRATE_LONG"],
        )
        self.download_service = DownloadService(
            file_downloader,
            self.download_semaphore,
            timeout_seconds=self.settings["DOWNLOAD_TIMEOUT_SECONDS"],
        )

        self._setup_events()
        self._setup_commands()

    def _start_status_reporter(self):
        reporter = getattr(self, "status_reporter", None)
        if reporter is not None:
            reporter.start()

    def _setup_events(self):
        @self.bot.event
        async def on_ready():
            async with self._ready_lock:
                if self._ready_initialized:
                    self._start_status_reporter()
                    logger.info("Discord Gateway に再接続しました")
                    return

                try:
                    Path(self.settings["DOWNLOAD_DIR"]).mkdir(
                        parents=True, exist_ok=True
                    )
                    ensure_tmp_dir(self.settings["DOWNLOAD_TMP_DIR"])
                    removed = cleanup_stale_tmp(
                        self.settings["DOWNLOAD_TMP_DIR"],
                        self.settings["TMP_MAX_AGE_MINUTES"],
                    )
                    if removed:
                        logger.info(f"Removed {removed} stale tmp file(s)")

                    setup_activity = setup_bot_activity(self.bot)
                    await setup_activity()
                    await self._sync_commands()
                    if getattr(self, "player_manager", None) is not None:
                        from bot.music.handoff import restore_handoff

                        try:
                            await restore_handoff(
                                self.bot,
                                self.player_manager,
                                Path(
                                    os.getenv(
                                        "PLAYBACK_HANDOFF_PATH",
                                        "/app/data/playback-handoff.json",
                                    )
                                ),
                            )
                        except Exception:
                            logger.exception(
                                "Could not restore playback handoff; saved file was retained"
                            )
                except Exception:
                    logger.exception("Bot initialization failed")
                    return

                self._ready_initialized = True
                self._start_status_reporter()
                # deploy/deploy.sh はこのログを起動完了の判定に使用する。
                logger.info(f"{self.bot.user} としてログインしました！")
                logger.info(f"サーバー数: {len(self.bot.guilds)}")

    def _setup_commands(self):
        setup_music_commands(self.bot, self.player_manager, self.music_control)
        setup_download_commands(
            self.bot,
            self.download_service,
            self.settings["SUPPORTED_QUALITIES"],
        )
        setup_general_commands(self.bot)

    async def _setup(self):
        self._loop_monitor = asyncio.create_task(_monitor_event_loop())
        await self._setup_web()
        if os.environ.get("MUSIC_MCP_ENABLED") == "1":
            from bot.music.mcp_discord import MusicMcpListener, config_from_env

            try:
                listener = MusicMcpListener()
                await listener.start(self.bot, self.music_control, config_from_env(os.environ))
                self.music_mcp = listener
            except (ImportError, ValueError, OSError):
                logger.error("Music MCP stayed disabled: check dependencies and configuration")

    async def _setup_web(self):
        from bot.web.configuration import WebConfig
        from bot.web.server import WebServer

        config = WebConfig.from_env()
        if config:
            self.web_server = WebServer(
                self.bot, self.music_control, self.download_service, config
            )
            await self.web_server.start()

    async def _sync_commands(self):
        logger.info("Syncing slash commands...")
        global_synced = await self.bot.tree.sync()
        logger.info(f"Synced {len(global_synced)} global command(s)")

        for cmd in global_synced:
            logger.info(f"  - /{cmd.name}: {cmd.description}")

    def run(self):
        try:
            # 前回の異常終了で残ったプロセスだけを、Gateway 接続前に掃除する。
            force_kill_ffmpeg_processes()
            # discord.py の再接続待ちは最大約17分まで伸びる。接続エラーを
            # 呼び出し元へ返し、上限60秒の再試行ループでBotを作り直す。
            self.bot.run(DISCORD_TOKEN, reconnect=False)
        except KeyboardInterrupt:
            logger.info("ボットが手動で停止されました")
        except RETRYABLE_DISCORD_ERRORS:
            raise
        except Exception as e:
            logger.error(f"ボット起動エラー: {e}")
            self._handle_startup_errors(e)
            raise
        finally:
            logger.info("ボット終了時のクリーンアップを実行中...")
            from bot.youtube.workers import close_workers

            close_workers()
            try:
                removed = cleanup_stale_tmp(
                    self.settings["DOWNLOAD_TMP_DIR"],
                    max_age_minutes=0,
                )
                logger.info(f"Tmp cleanup on shutdown: {removed} file(s)")
                force_kill_ffmpeg_processes()
            except Exception as cleanup_error:
                logger.warning(f"クリーンアップエラー: {cleanup_error}")

    def _handle_startup_errors(self, error):
        import discord

        if isinstance(error, discord.LoginFailure):
            print("❌ Discordトークンが無効です。")
        elif isinstance(error, discord.errors.PrivilegedIntentsRequired):
            print(
                "❌ 特権インテントが必要です。Developer Portal で有効化してください。"
            )
        else:
            print(f"❌ 予期しないエラー: {error}")


def main():
    retry_count = 0
    while True:
        app = None
        try:
            app = YouTubeBotMain()
            app.run()
            return
        except KeyboardInterrupt:
            logger.info("Bot stopped by user")
            return
        except RETRYABLE_DISCORD_ERRORS as e:
            if app is not None and app._ready_initialized:
                retry_count = 0
            retry_count += 1
            wait_seconds = _discord_retry_wait_seconds(retry_count)
            logger.warning(
                "Discord接続に失敗しました (%s): %s / %d秒後に再試行します。",
                e.__class__.__name__,
                e,
                wait_seconds,
            )
            time.sleep(wait_seconds)
        except Exception:
            logger.exception("Unexpected error")
            raise


if __name__ == "__main__":
    main()
