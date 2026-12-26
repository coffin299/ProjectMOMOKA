# SABR / 音声 URL 欠落まわりの回帰テスト（モック中心。実機再生は対象外）
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

# リポジトリルートを import パスへ入れる
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _sabr_info() -> dict:
    """音声フォーマットに URL が無く、storyboard だけ URL がある SABR 風 info。"""
    return {
        "id": "sabr123",
        "formats": [
            {
                "format_id": "sb0",
                "protocol": "mhtml",
                "acodec": "none",
                "vcodec": "none",
                "url": "https://i.ytimg.com/sb/storyboard.jpg",
            },
            {
                "format_id": "251",
                "acodec": "opus",
                "vcodec": "none",
                "protocol": "https",
            },
            {
                "format_id": "137",
                "acodec": "none",
                "vcodec": "avc1",
                "protocol": "https",
                "url": "https://example.invalid/video",
            },
        ],
        "requested_formats": [
            {
                "format_id": "251",
                "acodec": "opus",
                "vcodec": "none",
                "protocol": "https",
            }
        ],
    }


def _audio_ok_info() -> dict:
    """選択音声フォーマットに実 URL がある info。"""
    return {
        "id": "ok123",
        "format_id": "251",
        "acodec": "opus",
        "vcodec": "none",
        "protocol": "https",
        "url": "https://example.invalid/audio",
        "formats": [
            {
                "format_id": "251",
                "acodec": "opus",
                "vcodec": "none",
                "protocol": "https",
                "url": "https://example.invalid/audio",
            }
        ],
        "requested_formats": [
            {
                "format_id": "251",
                "acodec": "opus",
                "vcodec": "none",
                "protocol": "https",
                "url": "https://example.invalid/audio",
            }
        ],
    }


def _video_only_info() -> dict:
    """映像のみに URL があり、音声が無い info。"""
    return {
        "id": "vid123",
        "formats": [
            {
                "format_id": "137",
                "acodec": "none",
                "vcodec": "avc1",
                "protocol": "https",
                "url": "https://example.invalid/video",
            }
        ],
        "requested_formats": [
            {
                "format_id": "137",
                "acodec": "none",
                "vcodec": "avc1",
                "protocol": "https",
                "url": "https://example.invalid/video",
            }
        ],
    }


def _progressive_info() -> dict:
    """音声付き progressive に URL がある info。"""
    return {
        "id": "prog123",
        "format_id": "18",
        "acodec": "mp4a.40.2",
        "vcodec": "avc1.42001E",
        "protocol": "https",
        "url": "https://example.invalid/progressive",
        "requested_formats": [
            {
                "format_id": "18",
                "acodec": "mp4a.40.2",
                "vcodec": "avc1.42001E",
                "protocol": "https",
                "url": "https://example.invalid/progressive",
            }
        ],
    }


class PlayableUrlTests(unittest.TestCase):
    def test_sabr_storyboard_is_not_playable(self) -> None:
        from MOMOKA.music.plugins.ytdlp_wrapper import _entry_has_playable_url

        self.assertFalse(
            _entry_has_playable_url(_sabr_info(), require_selected_audio=True)
        )

    def test_audio_url_is_playable(self) -> None:
        from MOMOKA.music.plugins.ytdlp_wrapper import _entry_has_playable_url

        self.assertTrue(
            _entry_has_playable_url(_audio_ok_info(), require_selected_audio=True)
        )

    def test_video_only_is_not_playable(self) -> None:
        from MOMOKA.music.plugins.ytdlp_wrapper import _entry_has_playable_url

        self.assertFalse(
            _entry_has_playable_url(_video_only_info(), require_selected_audio=True)
        )

    def test_progressive_with_audio_is_playable(self) -> None:
        from MOMOKA.music.plugins.ytdlp_wrapper import _entry_has_playable_url

        self.assertTrue(
            _entry_has_playable_url(_progressive_info(), require_selected_audio=True)
        )


class ExtractFallbackOrderTests(unittest.TestCase):
    def test_pot_provider_tries_cookie_less_first(self) -> None:
        from MOMOKA.music.plugins import ytdlp_wrapper as wrapper

        seen: list[bool] = []

        def fake_extract(opts, url, download=False):
            seen.append("cookiefile" in opts)
            return _audio_ok_info(), opts, None

        opts = {
            "cookiefile": "C:/fake/cookies.txt",
            "format": "bestaudio*/best*",
            "extractor_args": {"youtube": {}},
        }
        with patch.object(wrapper, "_bgutil_provider_base_url", "http://127.0.0.1:4416"):
            with patch.object(wrapper, "_extract_once", side_effect=fake_extract):
                info, used, _jar = wrapper._extract_with_fallbacks(
                    opts,
                    "https://www.youtube.com/watch?v=ok123",
                    download=False,
                    resolve_stream=True,
                )
        self.assertTrue(seen)
        self.assertFalse(seen[0])
        self.assertTrue(wrapper._entry_has_playable_url(info, require_selected_audio=True))
        self.assertNotIn("cookiefile", used)

    def test_age_restriction_falls_back_to_cookies(self) -> None:
        from MOMOKA.music.plugins import ytdlp_wrapper as wrapper

        seen: list[bool] = []

        def fake_extract(opts, url, download=False):
            has_cookie = "cookiefile" in opts
            seen.append(has_cookie)
            if not has_cookie:
                raise RuntimeError("Sign in to confirm your age. Use --cookies")
            return _audio_ok_info(), opts, None

        opts = {
            "cookiefile": "C:/fake/cookies.txt",
            "format": "bestaudio*/best*",
            "extractor_args": {"youtube": {}},
        }
        with patch.object(wrapper, "_bgutil_provider_base_url", "http://127.0.0.1:4416"):
            with patch.object(wrapper, "_extract_once", side_effect=fake_extract):
                info, used, _jar = wrapper._extract_with_fallbacks(
                    opts,
                    "https://www.youtube.com/watch?v=age123",
                    download=False,
                    resolve_stream=True,
                )
        self.assertIn(False, seen)
        self.assertIn(True, seen)
        self.assertLess(seen.index(False), seen.index(True))
        self.assertTrue(wrapper._entry_has_playable_url(info, require_selected_audio=True))
        self.assertIn("cookiefile", used)

    def test_sabr_cookie_attempt_does_not_succeed(self) -> None:
        from MOMOKA.music.plugins import ytdlp_wrapper as wrapper

        calls: list[tuple] = []

        def fake_extract(opts, url, download=False):
            clients = ((opts.get("extractor_args") or {}).get("youtube") or {}).get(
                "player_client"
            )
            calls.append((tuple(clients) if clients else None, "cookiefile" in opts))
            if "cookiefile" in opts:
                return _sabr_info(), opts, None
            return _audio_ok_info(), opts, None

        opts = {
            "cookiefile": "C:/fake/cookies.txt",
            "format": "bestaudio*/best*",
            "extractor_args": {"youtube": {}},
        }
        with patch.object(wrapper, "_bgutil_provider_base_url", "http://127.0.0.1:4416"):
            with patch.object(wrapper, "_extract_once", side_effect=fake_extract):
                info, used, _jar = wrapper._extract_with_fallbacks(
                    opts,
                    "https://www.youtube.com/watch?v=sabr123",
                    download=False,
                    resolve_stream=True,
                )
        self.assertTrue(calls)
        self.assertFalse(calls[0][1])
        self.assertNotIn("cookiefile", used)
        self.assertTrue(wrapper._entry_has_playable_url(info, require_selected_audio=True))


class PipeRetryPlanTests(unittest.TestCase):
    def test_plan_excludes_mweb_with_cookies(self) -> None:
        from MOMOKA.music.plugins.ytdlp_wrapper import youtube_pipe_retry_plan

        plan = youtube_pipe_retry_plan([])
        self.assertTrue(plan)
        for clients, use_cookies in plan:
            names = [str(name) for name in (clients or [])]
            self.assertFalse(use_cookies and "mweb" in names)

    def test_plan_skips_tried_combinations(self) -> None:
        from MOMOKA.music.plugins.ytdlp_wrapper import (
            next_youtube_pipe_retry,
            youtube_pipe_retry_plan,
        )

        tried = [(None, False)]
        plan = youtube_pipe_retry_plan(tried)
        self.assertNotIn((None, False), [(clients, cookies) for clients, cookies in plan])
        nxt = next_youtube_pipe_retry(tried)
        self.assertIsNotNone(nxt)
        self.assertNotEqual(nxt, (None, False))


class CircuitBreakerTests(unittest.TestCase):
    def test_three_failures_halt_and_keep_queue(self) -> None:
        from MOMOKA.music.playback_guard import (
            note_no_audio_failure,
            queue_consumption_halted,
        )

        state = SimpleNamespace(
            consecutive_no_audio_failures=0,
            playback_halted=False,
            queue=["a", "b", "c"],
        )
        self.assertFalse(note_no_audio_failure(state))
        self.assertFalse(note_no_audio_failure(state))
        self.assertTrue(note_no_audio_failure(state))
        self.assertTrue(queue_consumption_halted(state))
        self.assertEqual(state.queue, ["a", "b", "c"])

    def test_success_resets_counter(self) -> None:
        from MOMOKA.music.playback_guard import (
            note_no_audio_failure,
            queue_consumption_halted,
            reset_playback_guard,
        )

        state = SimpleNamespace(
            consecutive_no_audio_failures=0,
            playback_halted=False,
        )
        note_no_audio_failure(state)
        note_no_audio_failure(state)
        reset_playback_guard(state)
        self.assertEqual(state.consecutive_no_audio_failures, 0)
        self.assertFalse(queue_consumption_halted(state))
        self.assertFalse(note_no_audio_failure(state))


class MusicAudioSourceInitTests(unittest.TestCase):
    def test_init_does_not_reference_undefined_stream_url(self) -> None:
        import ast

        source = (_ROOT / "MOMOKA" / "music" / "plugins" / "audio_mixer.py").read_text(
            encoding="utf-8"
        )
        tree = ast.parse(source)
        init_fn = None
        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == "MusicAudioSource":
                for item in node.body:
                    if isinstance(item, ast.FunctionDef) and item.name == "__init__":
                        init_fn = item
                        break
        self.assertIsNotNone(init_fn)
        undefined = [
            child.id
            for child in ast.walk(init_fn)
            if isinstance(child, ast.Name) and child.id == "stream_url"
        ]
        self.assertEqual(undefined, [])
        arg_names = [arg.arg for arg in init_fn.args.args]
        self.assertIn("source", arg_names)


if __name__ == "__main__":
    unittest.main()
