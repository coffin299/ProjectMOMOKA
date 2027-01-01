# Twitch 自動読み上げの回帰テスト（VC 在室判定 / IRC パーサ / ライブ判定）
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

# リポジトリルートを import パスへ入れる
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from MOMOKA.tts.voice_presence import voice_channel_has_human
from MOMOKA.tts.twitch_irc import parse_irc_line
from MOMOKA.tts.twitch_live import parse_live_logins


class VoiceChannelHumanDetectionTests(unittest.TestCase):
    def test_uncached_human_counts_as_present(self) -> None:
        guild = SimpleNamespace(get_member=lambda _user_id: None)
        channel = SimpleNamespace(
            guild=guild,
            voice_states={1: object(), 99: object()},
        )
        self.assertTrue(voice_channel_has_human(channel, bot_user_id=1))

    def test_only_bot_is_empty(self) -> None:
        bot = SimpleNamespace(bot=True)
        guild = SimpleNamespace(get_member=lambda user_id: bot if user_id == 1 else None)
        channel = SimpleNamespace(guild=guild, voice_states={1: object()})
        self.assertFalse(voice_channel_has_human(channel, bot_user_id=1))

    def test_cached_other_bot_is_not_human(self) -> None:
        members = {
            1: SimpleNamespace(bot=True),
            2: SimpleNamespace(bot=True),
        }
        guild = SimpleNamespace(get_member=lambda user_id: members.get(user_id))
        channel = SimpleNamespace(guild=guild, voice_states={1: object(), 2: object()})
        self.assertFalse(voice_channel_has_human(channel, bot_user_id=1))


class TwitchIrcParseTests(unittest.TestCase):
    def test_privmsg_with_tags(self) -> None:
        line = (
            "@badge-info=;display-name=EnryyVIII;emotes= "
            ":enryyviii!enryyviii@enryyviii.tmi.twitch.tv PRIVMSG #xqc :LOL"
        )
        tags, prefix, command, params = parse_irc_line(line)
        self.assertEqual(command, "PRIVMSG")
        self.assertEqual(prefix.split("!", 1)[0], "enryyviii")
        self.assertEqual(params, ["#xqc", "LOL"])
        self.assertEqual(tags.get("display-name"), "EnryyVIII")


class TwitchLiveParseTests(unittest.TestCase):
    def test_null_user_entries_are_ignored(self) -> None:
        payload = {
            "data": {
                "users": [
                    {"login": "twitch", "stream": None},
                    {"login": "coffinnoob299", "stream": {"type": "live"}},
                    None,
                ]
            }
        }
        self.assertEqual(parse_live_logins(payload), {"coffinnoob299"})


if __name__ == "__main__":
    unittest.main()
