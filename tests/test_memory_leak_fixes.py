# メモリリーク修正の回帰テスト（モック中心。実 RSS / ViewStore は対象外）
from __future__ import annotations

import asyncio
import inspect
import logging
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# リポジトリルートを import パスへ入れる
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


class MemoryMonitorTests(unittest.TestCase):
    def test_snapshot_line_contains_required_fields(self) -> None:
        from MOMOKA.utilities.memory_monitor import collect_snapshot, format_snapshot_line

        line = format_snapshot_line(collect_snapshot())
        self.assertIn("[MEM]", line)
        self.assertIn("rss=", line)
        self.assertIn("handles=", line)
        self.assertIn("tasks=", line)
        self.assertIn("threads=", line)
        self.assertIn("child_ffmpeg=", line)
        self.assertIn("log_q=", line)
        self.assertIn("log_drop=", line)
        self.assertIn("mpl=", line)
        self.assertIn("disk_cache=", line)

    def test_matplotlib_unimported_is_minus_one(self) -> None:
        from MOMOKA.utilities import memory_monitor

        with patch.dict(sys.modules, {"matplotlib.pyplot": None}):
            self.assertEqual(memory_monitor._matplotlib_fignums(), -1)


class DiscordLogQueueTests(unittest.IsolatedAsyncioTestCase):
    async def test_queue_caps_and_counts_drops(self) -> None:
        from MOMOKA.services.discord_handler import DiscordLogHandler

        bot = MagicMock()
        bot.loop = asyncio.get_running_loop()
        handler = DiscordLogHandler(bot, channel_ids=[], interval=60.0)
        handler.queue = asyncio.Queue(maxsize=3)
        logger = logging.getLogger("test.discord.queue")
        logger.handlers = []
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)
        logger.propagate = False
        for i in range(10):
            logger.info("overflow-%s", i)
        self.assertLessEqual(handler.queue.qsize(), 3)
        self.assertGreater(handler.dropped_count, 0)
        logger.removeHandler(handler)
        handler._closed = True
        if handler._task is not None:
            handler._task.cancel()


class YtdlpJobTests(unittest.IsolatedAsyncioTestCase):
    async def test_timeout_waits_for_worker(self) -> None:
        from MOMOKA.utilities.ytdlp_job import YtdlpAbortFlag, run_ytdlp_job

        flag = YtdlpAbortFlag()
        finished = {"ok": False}

        def worker() -> str:
            while not flag.aborted:
                time.sleep(0.01)
            finished["ok"] = True
            return "stopped"

        with self.assertRaises(asyncio.TimeoutError):
            await run_ytdlp_job(worker, timeout=0.05, flag=flag)
        self.assertTrue(flag.aborted)
        self.assertTrue(finished["ok"])

    async def test_extract_semaphore_caps_concurrency(self) -> None:
        from MOMOKA.music.plugins import ytdlp_wrapper as wrapper

        wrapper._extract_semaphore = asyncio.Semaphore(3)
        # 同期 sleep で同時実行を観測する
        inflight = {"n": 0, "max": 0}

        def blocking() -> None:
            inflight["n"] += 1
            inflight["max"] = max(inflight["max"], inflight["n"])
            time.sleep(0.08)
            inflight["n"] -= 1

        await asyncio.gather(
            *[
                wrapper._run_music_extract_job(
                    blocking, timeout=2.0, flag=wrapper.YtdlpAbortFlag()
                )
                for _ in range(6)
            ]
        )
        self.assertLessEqual(inflight["max"], 3)


class NicoCacheTests(unittest.TestCase):
    def test_release_deletes_unreferenced_file(self) -> None:
        from MOMOKA.music.plugins import ytdlp_wrapper as wrapper

        wrapper.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path = wrapper.CACHE_DIR / "unit_nico_cache_test.bin"
        path.write_bytes(b"abc")
        wrapper.retain_nico_cache_file(str(path))
        self.assertTrue(path.exists())
        wrapper.release_nico_cache_file(str(path))
        self.assertFalse(path.exists())


class PersistentLogTests(unittest.TestCase):
    def test_tail_respects_max_bytes(self) -> None:
        from MOMOKA.GUI.persistent_log import read_log_tail_lines

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sample.log"
            path.write_text(("x" * 100 + "\n") * 50, encoding="utf-8")
            lines = read_log_tail_lines(max_lines=100, path=path, max_bytes=1024)
            joined = "\n".join(lines)
            self.assertLessEqual(len(joined.encode("utf-8")), 1024)

    def test_history_cache_has_ttl_fields(self) -> None:
        from MOMOKA.GUI import persistent_log

        self.assertGreater(persistent_log._HISTORY_CACHE_TTL_SEC, 0)
        self.assertGreater(persistent_log._ROTATE_MAX_BYTES, 0)


class ImageBudgetTests(unittest.IsolatedAsyncioTestCase):
    def test_default_budget_uses_eight_mib(self) -> None:
        from MOMOKA.llm.llm_cog import LLMCog

        cog = LLMCog.__new__(LLMCog)
        cog.llm_config = {}
        budget = LLMCog._new_image_budget(cog)
        self.assertEqual(budget["max_image_bytes"], 8 * 1024 * 1024)
        self.assertEqual(budget["remain_images"], 8)

    def test_try_acquire_runs_before_image_collection(self) -> None:
        from MOMOKA.llm.llm_cog import LLMCog

        mention_src = inspect.getsource(LLMCog.on_message)
        chat_src = inspect.getsource(LLMCog.chat_slash.callback)
        self.assertLess(mention_src.find("try_acquire"), mention_src.find("_handle_llm_message_with_slot"))
        self.assertLess(chat_src.find("try_acquire"), chat_src.find("_process_image_url"))

    async def test_deep_reply_chain_limits_image_downloads(self) -> None:
        from MOMOKA.llm.llm_cog import LLMCog

        cog = LLMCog.__new__(LLMCog)
        cog.llm_config = {"max_messages": 2, "max_images": 5, "max_images_per_request": 2}
        cog.bot = MagicMock()
        cog.bot.user = SimpleNamespace(id=1)
        cog.jst = timezone(timedelta(hours=9))
        cog.conversation_threads = {}
        downloads: list[int] = []

        async def fake_prepare(msg, include_reply_chain=True, image_budget=None):
            downloads.append(int(msg.id))
            if image_budget is not None:
                image_budget["remain_images"] = int(image_budget.get("remain_images", 0)) - 1
            return ([{"type": "image_url"}], "text")

        cog._prepare_multimodal_content = fake_prepare
        cog._format_user_text_for_api = lambda *args, **kwargs: "t"
        cog._truncate_conversation_history = lambda history: history

        def make_msg(msg_id: int, parent=None):
            msg = MagicMock()
            msg.id = msg_id
            msg.author = SimpleNamespace(id=99)
            msg.content = "hello"
            msg.created_at = datetime.now(timezone.utc)
            msg.guild = SimpleNamespace(id=7)
            msg.channel = MagicMock()
            if parent is None:
                msg.reference = None
            else:
                msg.reference = SimpleNamespace(message_id=parent.id, resolved=parent)
            return msg

        chain = None
        for idx in range(10, 0, -1):
            chain = make_msg(idx, chain)
        latest = make_msg(11, chain)
        budget = {"remain_images": 2, "remain_bytes": 10_000_000, "max_image_bytes": 8_000_000}
        await LLMCog._collect_conversation_history(cog, latest, image_budget=budget)
        # 深さ上限は max_messages * 2 = 4
        self.assertLessEqual(len(downloads), 4)

    async def test_busy_slot_skips_image_processing(self) -> None:
        from MOMOKA.llm import llm_cog
        from MOMOKA.llm.llm_cog import LLMCog

        cog = LLMCog.__new__(LLMCog)
        cog.bot_id = "plana"
        cog.llm_config = {"error_msg": {"busy_error": "busy"}}
        cog.bot = MagicMock()
        cog.bot.user = SimpleNamespace(id=1, mentioned_in=MagicMock(return_value=True))
        cog.bot.get_context = AsyncMock(return_value=SimpleNamespace(valid=False))
        cog.bot.is_channel_allowed_for_bot = MagicMock(return_value=True)
        cog._is_reply_to_tracked_llm_response = MagicMock(return_value=False)
        cog._get_llm_client_for_channel = AsyncMock(
            return_value=SimpleNamespace(model_name_for_api_calls="model")
        )
        cog._safe_reply = AsyncMock()
        cog._create_support_view = MagicMock(return_value=None)
        cog._handle_llm_message_with_slot = AsyncMock()
        message = MagicMock()
        message.author.bot = False
        message.author.name = "user"
        message.author.id = 2
        message.guild = SimpleNamespace(name="g", id=3)
        message.channel = MagicMock()
        message.channel.id = 1
        message.mention_everyone = False
        limiter = MagicMock()
        limiter.try_acquire = AsyncMock(return_value=False)
        limiter.release = AsyncMock()
        with patch.object(llm_cog, "chat_limiter", limiter):
            await LLMCog.on_message(cog, message)
        cog._handle_llm_message_with_slot.assert_not_called()


class OverlayCapTests(unittest.IsolatedAsyncioTestCase):
    async def test_paused_overlay_is_skipped_and_cleaned(self) -> None:
        from MOMOKA.music.music_cog import MusicCog

        cog = MusicCog.__new__(MusicCog)
        source = MagicMock()
        state = MagicMock()
        state.voice_client = MagicMock()
        state.voice_client.is_connected.return_value = True
        state.voice_client.is_paused.return_value = True
        state.audio_lock = asyncio.Lock()
        cog.get_existing_guild_state = MagicMock(return_value=state)
        ok = await MusicCog.add_overlay_audio_source(cog, 1, "tts_1", source, 1.0)
        self.assertFalse(ok)
        source.cleanup.assert_called()

    async def test_tts_source_cap_removes_oldest(self) -> None:
        from MOMOKA.music.music_cog import MusicCog

        cog = MusicCog.__new__(MusicCog)
        source = MagicMock()
        mixer = MagicMock()
        mixer.sources = {"tts_a": object(), "tts_b": object(), "tts_c": object()}
        mixer.remove_source = AsyncMock()
        mixer.add_source = AsyncMock()
        mixer.active = True
        mixer._is_done = False
        state = MagicMock()
        state.voice_client = MagicMock()
        state.voice_client.is_connected.return_value = True
        state.voice_client.is_paused.return_value = False
        state.voice_client.is_playing.return_value = True
        state.voice_client.source = mixer
        state.audio_lock = asyncio.Lock()
        state.mixer = mixer
        state.is_playing = True
        state.current_track = object()
        state.get_current_position.return_value = 0
        state.volume = 1.0
        cog.get_existing_guild_state = MagicMock(return_value=state)
        cog._is_mixer_alive = MagicMock(return_value=True)
        cog._create_audio_mixer = MagicMock(return_value=mixer)
        ok = await MusicCog.add_overlay_audio_source(cog, 1, "tts_d", source, 1.0)
        self.assertTrue(ok)
        mixer.remove_source.assert_awaited()
        self.assertEqual(mixer.remove_source.await_args.args[0], "tts_a")


class EarthquakeMapTests(unittest.TestCase):
    def test_savefig_error_still_closes_figure(self) -> None:
        from MOMOKA.notifications import earthquake_map

        fig = MagicMock()
        fake_plt = MagicMock()
        fake_plt.figure.return_value = fig
        quake = {"lat": 35.0, "lon": 139.0, "max_scale": "3"}
        with patch.object(earthquake_map, "_ensure_map_libraries", return_value=True), patch.object(
            earthquake_map, "plt", fake_plt, create=True
        ), patch.object(earthquake_map, "_draw_single_map", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                earthquake_map.generate_single_map_sync(quake, "quake")
        fake_plt.close.assert_called_with(fig)


class R6CacheTests(unittest.TestCase):
    def test_lru_cap(self) -> None:
        from MOMOKA.tracker.r6s_tracker_cog import APICache

        cache = APICache(duration=3600)
        for i in range(140):
            cache.set(f"k{i}", i)
        self.assertLessEqual(len(cache.cache), 128)


class MemoryManagerShareTests(unittest.TestCase):
    def test_shared_returns_same_instance(self) -> None:
        from MOMOKA.llm.plugins import memory_manager as mm

        mm._SHARED_MEMORY_MANAGER = None
        bot = MagicMock()
        with patch.object(mm.MemoryManager, "_load_cache", return_value={}):
            a = mm.MemoryManager.shared(bot)
            b = mm.MemoryManager.shared(bot)
        self.assertIs(a, b)
        mm._SHARED_MEMORY_MANAGER = None


class EmptyResponseTrackingTests(unittest.IsolatedAsyncioTestCase):
    async def test_replaced_message_is_unregistered(self) -> None:
        from MOMOKA.llm.llm_cog import LLMCog

        cog = LLMCog.__new__(LLMCog)
        cog._active_response_messages = {}
        cog._active_response_registered_at = {}
        old = MagicMock()
        old.id = 1
        new = MagicMock()
        new.id = 2
        LLMCog._register_active_response(cog, old)

        async def fake_replace(sent_message, channel, content, view=None, track_active=False):
            if track_active:
                LLMCog._unregister_active_response(cog, sent_message)
                LLMCog._register_active_response(cog, new)
            return new

        cog._replace_waiting_with_content = fake_replace
        sent_message = await cog._replace_waiting_with_content(
            old, MagicMock(), "empty", track_active=True
        )
        LLMCog._unregister_active_response(cog, sent_message)
        self.assertEqual(cog._active_response_messages, {})


class ConversationTtlTests(unittest.TestCase):
    def test_expired_threads_and_empty_guild_keys_are_removed(self) -> None:
        from MOMOKA.llm.llm_cog import LLMCog

        cog = LLMCog.__new__(LLMCog)
        cog.llm_config = {"conversation_thread_ttl_seconds": 10}
        cog.conversation_threads = {1: {11: [{"role": "user", "content": "a"}]}}
        cog.conversation_thread_updated = {1: {11: time.time() - 100}}
        cog.message_to_thread = {1: {99: 11}}
        cog._active_response_messages = {}
        cog._active_response_registered_at = {}
        LLMCog._cleanup_old_threads(cog)
        self.assertNotIn(1, cog.conversation_threads)


class PlayCleanupSourceTests(unittest.TestCase):
    def test_play_next_keeps_failed_source_for_retry_path(self) -> None:
        from MOMOKA.music.music_cog import MusicCog

        src = inspect.getsource(MusicCog._play_next_song)
        self.assertIn("source_handed_off", src)
        self.assertIn("failed_source", src)
        self.assertIn("if source is not None and not source_handed_off", src)


class GuiPurgeStreamTests(unittest.TestCase):
    def test_mask_rewrites_without_loading_all_lines_api(self) -> None:
        from MOMOKA.GUI import user_data_purge

        self.assertTrue(callable(user_data_purge._rewrite_file_masking))
        self.assertEqual(user_data_purge._SEARCH_HIT_LIMIT, 200)


if __name__ == "__main__":
    unittest.main()
