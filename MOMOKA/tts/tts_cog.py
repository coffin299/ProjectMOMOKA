# PLANA/tts/tts_cog.py
import discord
from discord.ext import commands
from discord import app_commands
import aiohttp
import io
import asyncio
import json
import math
from pathlib import Path
import re
from typing import Dict, Optional, List, Any
import time
import uuid
import logging
import gc  # ガベージコレクションを追加
from urllib.parse import urlparse
from collections import defaultdict
from typing import Callable

try:
    from MOMOKA.music.music_cog import MusicCog
    from MOMOKA.music.plugins.audio_mixer import TTSAudioSource, MusicAudioSource
except ImportError:
    MusicCog = None
    TTSAudioSource = None
    MusicAudioSource = None

# MusicCog 未 import 時も get_cog 名を解決できるようフォールバックする
_MUSIC_COG_NAME = MusicCog.COG_NAME if MusicCog is not None else "music_cog"

try:
    from MOMOKA.tts.error.errors import TTSCogExceptionHandler
except ImportError as e:
    logging.getLogger("MOMOKA.tts").critical(
        "TTSCog: 必須コンポーネントのインポートに失敗しました。エラー: %s", e
    )
    TTSCogExceptionHandler = None

from MOMOKA.storage import (
    NS_SPEECH_DICTIONARY,
    NS_SPEECH_SETTINGS,
    NS_TTS_SETTINGS,
    NS_TTS_AUTOJOIN_CONFIG,
    NS_TWITCH_USER_CHANNELS,
    resolve_settings_db,
)
from MOMOKA.bots.registry import registry
from MOMOKA.tts.twitch_irc import ChatMessage, TwitchChatClient
from MOMOKA.tts.twitch_live import TwitchLiveChecker, TwitchLiveError
from MOMOKA.tts.twitch_speaker import TwitchGuildSpeaker

_TWITCH_LOGIN = re.compile(r"^[a-z0-9_]{1,25}$", re.IGNORECASE)


def _parse_twitch_channels(raw: str) -> tuple[str, ...]:
    """Parse comma/space-separated Twitch URLs or logins into unique logins."""
    channels: list[str] = []
    for item in re.split(r"[\s,、]+", raw.strip()):
        if not item:
            continue
        candidate = item
        if "://" in item or item.lower().startswith(("twitch.tv/", "www.twitch.tv/")):
            parsed = urlparse(item if "://" in item else "https://" + item)
            if parsed.netloc.lower() not in {"twitch.tv", "www.twitch.tv", "m.twitch.tv"}:
                raise ValueError(f"Twitch URLではありません: {item}")
            candidate = parsed.path.strip("/").split("/", 1)[0]
        candidate = candidate.lstrip("#").lower()
        if not _TWITCH_LOGIN.fullmatch(candidate):
            raise ValueError(f"Twitchチャンネル名が不正です: {item}")
        if candidate not in channels:
            channels.append(candidate)
    if not channels:
        raise ValueError("Twitch URLまたはチャンネル名を入力してください")
    return tuple(channels)


def voice_channel_has_human(
    channel: Optional[discord.abc.GuildChannel],
    bot_user_id: Optional[int],
) -> bool:
    """VC に人間が残っているかを voice_states で判定する。

    ``VoiceChannel.members`` は Members Intent 無効時に未キャッシュ利用者を落とすため使わない。
    """
    # チャンネルが無ければ人間なし
    if channel is None:
        return False
    # voice_states が無いオブジェクトは判定不能なので安全側で人間あり扱い
    voice_states = getattr(channel, "voice_states", None)
    if not isinstance(voice_states, dict):
        return True
    # ギルド（メンバーキャッシュ参照用）
    guild = getattr(channel, "guild", None)
    # voice_states のユーザーを順に見る
    for raw_user_id in voice_states:
        # ID を整数へ揃える
        user_id = int(raw_user_id)
        # 自ボットは人間ではない
        if bot_user_id is not None and user_id == int(bot_user_id):
            continue
        # キャッシュ上の Member。未キャッシュは人間として残す
        member = guild.get_member(user_id) if guild is not None else None
        # 未キャッシュ、またはボット以外なら人間がいる
        if member is None or not getattr(member, "bot", False):
            return True
    # 人間は見つからなかった
    return False


class TTSCog(commands.Cog, name="tts_cog"):
    """
    TTS Cog - Style-Bert-VITS2対応
    
    Note: KoboldCPPはLLM推論サーバーであり、TTSとは直接関係ありません。
    このCogはStyle-Bert-VITS2を使用してテキストを音声に変換します。
    KoboldCPPを使用している場合でも、LLM Cogが応答を生成すると、
    このCogが自動的にその応答を読み上げます（設定されている場合）。
    """
    # get_cog 用の正式名
    COG_NAME = "tts_cog"

    @staticmethod
    def _numeric_setting(config: dict, key: str, default, cast=float):
        """Read a numeric config value, treating YAML null as the documented default."""
        value = config.get(key)
        if value is None:
            return cast(default)
        try:
            return cast(value)
        except (TypeError, ValueError, OverflowError):
            logging.getLogger(__name__).warning(
                "Invalid TTS setting %s=%r; using default %r", key, value, default
            )
            return cast(default)

    def __init__(self, bot: commands.Bot):
        if TTSCogExceptionHandler is None:
            raise commands.ExtensionFailed(self.qualified_name,
                                           "必須コンポーネントTTSCogExceptionHandlerのインポート失敗")
        if TTSAudioSource is None:
            raise commands.ExtensionFailed(self.qualified_name,
                                           "必須コンポーネントTTSAudioSourceのインポート失敗")
        self.bot = bot
        self.config = bot.config.get('tts', {})

        # 合成は別プロセスで行い、Bot のイベントループとメモリから切り離す
        from MOMOKA.generator.tts.synthesizer import SynthesizerConfig
        from MOMOKA.generator.tts.worker import TTSWorkerClient
        tts_cfg = SynthesizerConfig(
            model_root=self.config.get('model_root', 'models/tts-models'),
            model_name=self.config.get('default_model_dir'),
            dictionary_dir=self.config.get('pyopenjtalk_dict_dir'),
            sample_rate=self._numeric_setting(self.config, 'sample_rate', 48000, int),  # Discord standard: 48kHz
            noise_scale=self._numeric_setting(self.config, 'noise_scale', 0.667),
            noise_w=self._numeric_setting(self.config, 'noise_w', 0.8),
            length_scale=self._numeric_setting(self.config, 'length_scale', 1.0),
            # CUDA の日本語 BERT 精度。未指定は fp16
            bert_dtype=str(self.config.get('bert_dtype', 'fp16')),
        )
        # null / 未設定は常駐。0 は合成ごと終了、正の数はその秒数アイドルで終了
        raw_idle = self.config.get("model_idle_unload_seconds", None)
        # YAML の null は Python の None
        if raw_idle is None:
            # ワーカーをアイドル終了させない
            idle_seconds = None
        else:
            # 数値へ変換する
            idle_seconds = float(raw_idle)
            # 負値も常駐扱い
            if idle_seconds < 0:
                # 無効化
                idle_seconds = None
        # 最後の合成から idle_seconds でワーカーを終了し、モデルメモリを OS へ返す
        self.tts_worker = TTSWorkerClient(
            tts_cfg,
            idle_shutdown_seconds=idle_seconds,
        )
        self.api_url = self.config.get('api_server_url')  # optional legacy
        self.api_key = self.config.get('api_key')

        self.default_model_id = self._numeric_setting(self.config, 'default_model_id', 0, int)
        self.default_style = self.config.get('default_style', 'Neutral')
        self.default_style_weight = self._numeric_setting(self.config, 'default_style_weight', 5.0)
        self.default_speed = self._numeric_setting(self.config, 'default_speed', 1.0)
        self.default_volume = self._numeric_setting(self.config, 'default_volume', 1.0)

        headers = {}
        if self.api_key:
            headers["X-API-KEY"] = self.api_key

        self.session = aiohttp.ClientSession(headers=headers)
        self.exception_handler = TTSCogExceptionHandler()

        self.tts_locks: Dict[int, asyncio.Lock] = {}

        self.available_models: List[Dict] = []
        self.models_loaded: bool = False

        # SettingsDB（TTS / 読み上げ設定）
        self.settings_db = resolve_settings_db(bot)
        self.channel_settings: Dict[int, Dict] = {}
        # ロード成功時のみ True。失敗時の空 dict 保存で DB を消さない
        self._channel_settings_loaded_ok = False
        self._load_settings()

        self.speech_settings: Dict[str, Dict[str, Any]] = {}
        # 読み上げ設定のロード成否（unload 全置換のガード）
        self._speech_settings_loaded_ok = False
        self._load_speech_settings()

        self.speech_dictionary: Dict[str, Dict[str, str]] = {}
        # 辞書ロード成否（失敗時の空保存を禁止）
        self._dictionary_loaded_ok = False
        # ギルド別のコンパイル済み置換パターン
        self._dictionary_patterns: Dict[str, Any] = {}
        self._load_dictionary()

        # Discord user ID -> Twitch login(s), persisted in SettingsDB.
        self.twitch_user_channels: Dict[int, tuple[str, ...]] = {}
        self._twitch_users_loaded_ok = False
        self._load_twitch_users()
        self.auto_join_on_stream = self._load_tts_autojoin()
        self._auto_join_paused: Dict[int, set[int]] = {}
        self._auto_join_wakeup = asyncio.Event()
        self._live_channels: Optional[set[str]] = None
        self._live_checker = TwitchLiveChecker(self.session)
        self._twitch_speakers: Dict[int, TwitchGuildSpeaker] = {}
        self._twitch_routes: Dict[str, set[int]] = {}
        self._twitch_client_task: Optional[asyncio.Task] = None
        self._live_monitor_task: Optional[asyncio.Task] = None
        self._twitch_channels: frozenset[str] = frozenset()

        logging.getLogger(__name__).info(
            "TTSCog loaded (Internal Style-Bert-VITS2 wrapper, AudioMixer enabled)"
        )

    def _bot_id_key(self) -> str:
        """自 Bot の bot_id を返す。"""
        # Momoka.bot_id があればそれを使う
        return str(getattr(self.bot, "bot_id", None) or "plana")

    def _partner_voice_block_message(
        self,
        guild_id: int,
        channel_id: int,
    ) -> Optional[str]:
        """相方が同 VC にいる場合の拒否メッセージ。いなければ None。"""
        # 相方が同 channel に接続中か判定する
        if not registry.partner_in_voice_channel(self._bot_id_key(), guild_id, channel_id):
            # ブロック不要
            return None
        # 相方表示名を解決する
        partner_name = registry.display_name(registry.partner_id(self._bot_id_key()))
        # MusicCog の config 文言を再利用する
        music_cog = self.bot.get_cog(_MUSIC_COG_NAME)
        # MusicCog があればメッセージキーから組み立てる
        if music_cog and hasattr(music_cog, "exception_handler"):
            # music_config の partner_already_in_voice を使う
            return music_cog.exception_handler.get_message(
                "partner_already_in_voice",
                partner_name=partner_name,
            )
        # MusicCog 未ロード時の英語フォールバック
        return (
            f"❌ **{partner_name}** is already connected to this voice channel. "
            "PLANA and ARONA cannot join the same VC at once."
        )

    async def cog_load(self):
        logging.getLogger(__name__).info("TTSCog loaded. Preparing internal synthesizer...")
        await self.fetch_available_models()  # still useful for UI and IDs
        self._live_monitor_task = asyncio.create_task(
            self._twitch_live_loop(), name="twitch-tts-live-monitor"
        )
        # 小さい辞書の定期掃除
        self._dict_sweep_task = asyncio.create_task(
            self._sweep_small_dicts_loop(), name="tts-dict-sweep"
        )

    async def _sweep_small_dicts_loop(self) -> None:
        """期限切れ・空エントリを定期削除する。"""
        while True:
            try:
                await asyncio.sleep(3600)
                # 未ロックの TTS ロック
                for guild_id, lock in list(self.tts_locks.items()):
                    if not lock.locked():
                        self.tts_locks.pop(guild_id, None)
                # 空の auto_join_paused
                for guild_id, paused in list(self._auto_join_paused.items()):
                    if not paused:
                        self._auto_join_paused.pop(guild_id, None)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass

    def purge_user_runtime(self, user_id: int) -> int:
        """メモリ上の auto_join_users から指定ユーザーを除去する。"""
        # 除去件数
        removed = 0
        # ギルド設定を走査する
        for _guild_id, settings in list(getattr(self, "speech_settings", {}) or {}).items():
            # dict 以外は無視
            if not isinstance(settings, dict):
                continue
            # 一覧
            users = settings.get("auto_join_users")
            # list 以外は無視
            if not isinstance(users, list):
                continue
            # 除去前件数
            before = len(users)
            # 対象以外を残す
            settings["auto_join_users"] = [u for u in users if int(u) != int(user_id)]
            # 差分を加算
            removed += before - len(settings["auto_join_users"])
        # 件数を返す
        return removed

    async def cog_unload(self):
        """Cogのアンロード時にリソースをクリーンアップ"""
        # ロード成功時のみ保存し、失敗時の空データで DB を消さない
        self._save_settings()
        # 読み上げも同様にガード付き保存
        self._save_speech_settings()
        # 辞書も同様にガード付き保存
        self._save_dictionary()

        sweep = getattr(self, "_dict_sweep_task", None)
        if sweep is not None:
            sweep.cancel()
        # Stop stream monitoring and IRC before closing the shared HTTP session.
        tasks = [task for task in (self._live_monitor_task, self._twitch_client_task) if task]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._live_monitor_task = None
        self._twitch_client_task = None
        for speaker in list(self._twitch_speakers.values()):
            await speaker.close()
        self._twitch_speakers.clear()
        self._twitch_routes.clear()
        
        # TTS ワーカープロセスを終了してモデルのメモリを解放
        try:
            await self.tts_worker.close()
        except Exception as e:  # noqa: BLE001
            logging.getLogger(__name__).warning("[TTSCog] TTS ワーカー停止エラー: %s", e)
        
        # aiohttpセッションのクローズ
        if self.session and not self.session.closed:
            await self.session.close()
        
        # ロック辞書のクリア
        self.tts_locks.clear()
        
        # ガベージコレクションを強制実行
        gc.collect()
        
        logging.getLogger(__name__).info("TTSCog unloaded and session closed.")

    def _load_settings(self):
        # 毎回ロード前に未成功扱いへ戻す
        self._channel_settings_loaded_ok = False
        try:
            # SettingsDB からチャンネル別 TTS 設定を読む
            data = self.settings_db.load(NS_TTS_SETTINGS)
            # 未設定（空テーブル）は正当な空データとして受理する
            if data is None:
                # メモリは空でよい
                self.channel_settings = {}
                # 空でもロード自体は成功扱い
                self._channel_settings_loaded_ok = True
            elif isinstance(data, dict):
                self.channel_settings = {int(k): v for k, v in data.items()}
                # 形状正常なので保存を許可する
                self._channel_settings_loaded_ok = True
                logging.getLogger(__name__).info(
                    "[TTSCog] モデル設定を読み込みました: %dチャンネル", len(self.channel_settings)
                )
            else:
                # 不正形状はメモリを空にしつつ保存禁止のまま
                self.channel_settings = {}
                logging.getLogger(__name__).warning(
                    "[TTSCog] モデル設定の形状が不正なため保存を無効化します"
                )
        except Exception as e:
            logging.getLogger(__name__).error("[TTSCog] モデル設定読み込みエラー: %s", e)
            # 失敗時は空メモリのまま loaded_ok=False を維持する
            self.channel_settings = {}

    def _save_settings(self):
        # ロード失敗時は全置換で DB を消さない
        if not self._channel_settings_loaded_ok:
            # スキップ理由を残す
            logging.getLogger(__name__).warning(
                "[TTSCog] モデル設定が未ロードのため保存をスキップします"
            )
            # 書き込まない
            return
        try:
            # キーを文字列にして保存する
            data = {str(k): v for k, v in self.channel_settings.items()}
            self.settings_db.save(NS_TTS_SETTINGS, data)
        except Exception as e:
            logging.getLogger(__name__).error("[TTSCog] モデル設定保存エラー: %s", e)

    def _load_speech_settings(self):
        # 毎回ロード前に未成功扱いへ戻す
        self._speech_settings_loaded_ok = False
        try:
            # SettingsDB からギルド別読み上げ設定を読む
            data = self.settings_db.load(NS_SPEECH_SETTINGS)
            # 未設定は空 dict として成功扱い
            if data is None:
                # メモリを空にする
                self.speech_settings = {}
                # ロード成功として保存を許可する
                self._speech_settings_loaded_ok = True
            elif isinstance(data, dict):
                self.speech_settings = data
                # 正常読み込み完了
                self._speech_settings_loaded_ok = True
                logging.getLogger(__name__).info(
                    "[TTSCog] 読み上げ設定を読み込みました: %dギルド", len(self.speech_settings)
                )
            else:
                # 不正形状は保存禁止のまま空にする
                self.speech_settings = {}
                logging.getLogger(__name__).warning(
                    "[TTSCog] 読み上げ設定の形状が不正なため保存を無効化します"
                )
        except Exception as e:
            logging.getLogger(__name__).error("[TTSCog] 読み上げ設定読み込みエラー: %s", e)
            # 失敗時は空メモリのまま loaded_ok=False
            self.speech_settings = {}

    def _save_speech_settings(self, guild_id: Optional[int] = None):
        # ロード失敗時は DB を触らない
        if not self._speech_settings_loaded_ok:
            # スキップを明示する
            logging.getLogger(__name__).warning(
                "[TTSCog] 読み上げ設定が未ロードのため保存をスキップします"
            )
            # 終了
            return
        try:
            # 単一ギルド更新は他ギルドを巻き込む全置換を避ける
            if guild_id is not None:
                # 永続化キーは文字列ギルド ID
                guild_key = str(guild_id)
                # 対象ギルドの現在メモリ内容だけを渡す
                guild_data = self.speech_settings.get(guild_key, {})
                # save_guild で当該ギルドのみ upsert する
                self.settings_db.save_guild(
                    NS_SPEECH_SETTINGS, guild_id, guild_data
                )
            else:
                # unload 等の全体保存パス
                self.settings_db.save(NS_SPEECH_SETTINGS, self.speech_settings)
        except Exception as e:
            logging.getLogger(__name__).error("[TTSCog] 読み上げ設定保存エラー: %s", e)

    def _get_guild_speech_settings(self, guild_id: int) -> Dict[str, Any]:
        guild_id_str = str(guild_id)
        if guild_id_str not in self.speech_settings:
            # 参照時は作らず既定を返す。変更時だけ保存経路で作る
            return {
                "speech_channel_id": None,
                "auto_join_users": [],
                "enable_notifications": True,
                "volume": self.default_volume,
            }
        self.speech_settings[guild_id_str].setdefault("enable_notifications", True)
        self.speech_settings[guild_id_str].setdefault("volume", self.default_volume)
        return self.speech_settings[guild_id_str]

    def _ensure_guild_speech_settings(self, guild_id: int) -> Dict[str, Any]:
        """設定変更時にだけギルドエントリを作る。"""
        # キー
        guild_id_str = str(guild_id)
        # 無ければ既定で作る
        if guild_id_str not in self.speech_settings:
            self.speech_settings[guild_id_str] = {
                "speech_channel_id": None,
                "auto_join_users": [],
                "enable_notifications": True,
                "volume": self.default_volume,
            }
        # 既存を返す
        return self._get_guild_speech_settings(guild_id)

    def _disable_speech_readout(self, guild_id: int) -> None:
        """チャンネル読み上げを規定の無効に戻す。"""
        # ギルド設定を取る
        settings = self._ensure_guild_speech_settings(guild_id)
        # すでに無効なら保存しない
        if settings.get("speech_channel_id") is None:
            # 変更なし
            return
        # 参加中オーバーライドを消す
        settings["speech_channel_id"] = None
        # 再起動後も無効のままにする
        self._save_speech_settings(guild_id)

    def _get_channel_settings(self, channel_id: int) -> Dict:
        if channel_id not in self.channel_settings:
            return {
                "model_id": self.default_model_id,
                "style": self.default_style,
                "style_weight": self.default_style_weight,
                "speed": self.default_speed
            }
        return self.channel_settings[channel_id]

    def _set_channel_settings(self, channel_id: int, settings: Dict):
        self.channel_settings[channel_id] = settings
        self._save_settings()

    async def fetch_available_models(self) -> bool:
        # レガシー API URL が未設定なら無効な HTTP リクエストを行わない
        if not self.api_url:
            return False
        try:
            async with self.session.get(f"{self.api_url}/models/info") as response:
                if response.status == 200:
                    data = await response.json()
                    self.available_models = data.get('models', []) if isinstance(data, dict) else data
                    self.models_loaded = True
                    print(f"✓ [TTSCog] {len(self.available_models)}個のモデルを検出")
                    return True
                return False
        except aiohttp.ClientConnectorError:
            return False
        except Exception:
            return False

    def get_model_name(self, model_id: int) -> str:
        for model in self.available_models:
            if isinstance(model, dict) and model.get('id') == model_id:
                return model.get('name', f"Model {model_id}")
        return f"Model {model_id}"

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild or message.embeds:
            return

        guild_settings = self._get_guild_speech_settings(message.guild.id)
        if message.channel.id != guild_settings.get("speech_channel_id"):
            return

        voice_client = message.guild.voice_client
        # 未接続・チャンネル不明・空本文は読み上げ対象外とする
        if (
            not voice_client
            or not voice_client.is_connected()
            or voice_client.channel is None
            or not message.clean_content
        ):
            return

        lock = self._get_tts_lock(message.guild.id)
        if lock.locked():
            return

        # 連続投稿のキュー化・再生完了待ちは別タスクで扱うため、ここでは合成開始までを排他する
        async with lock:
            # ロック取得中に切断された場合に備え、再度チャンネル存在を確認する
            if not voice_client.is_connected() or voice_client.channel is None:
                return
            channel_settings = self._get_channel_settings(voice_client.channel.id)
            await self._handle_say_logic(
                message.guild, message.clean_content,
                channel_settings["model_id"], channel_settings["style"],
                channel_settings["style_weight"], channel_settings["speed"],
                guild_settings.get("volume", self.default_volume)
            )




    def _music_occupies_voice(self, guild_id: int) -> bool:
        """MusicCog が再生中・キューあり・ミキサーに music を持つ場合は True。"""
        # MusicCog を取得する
        music_cog: Optional[MusicCog] = self.bot.get_cog(_MUSIC_COG_NAME)
        # 未ロードなら音楽占有なし
        if music_cog is None:
            # 占有していない
            return False
        # 既存ギルド状態だけを見る（新規作成しない）
        music_state = None
        # get_existing_guild_state があればそれを使う
        if hasattr(music_cog, "get_existing_guild_state"):
            # 削除済みを復活させない API
            music_state = music_cog.get_existing_guild_state(guild_id)
        # フォールバック
        elif hasattr(music_cog, "_get_guild_state"):
            # 旧 API
            music_state = music_cog._get_guild_state(guild_id)
        # 状態が無ければ占有なし
        if music_state is None:
            # 音楽なし
            return False
        # 再生中なら占有
        if getattr(music_state, "is_playing", False):
            # 再生中
            return True
        # キューに曲が残っていれば占有
        queue = getattr(music_state, "queue", None)
        if queue is not None and not queue.empty():
            # キューあり
            return True
        # ミキサーに music ソースがあれば占有
        mixer = getattr(music_state, "mixer", None)
        if mixer is not None and hasattr(mixer, "get_source") and mixer.get_source("music") is not None:
            # music ソース残存
            return True
        # いずれも無ければ占有なし
        return False

    def _music_state(self, guild_id: int):
        """既存の音楽ギルド状態だけを返す。無ければ None。"""
        # MusicCog を取得する
        music_cog: Optional[MusicCog] = self.bot.get_cog(_MUSIC_COG_NAME)
        # 未ロードなら状態なし
        if music_cog is None or not hasattr(music_cog, "get_existing_guild_state"):
            # 作成しない
            return None
        # 既存状態のみ
        return music_cog.get_existing_guild_state(guild_id)

    def _active_voice_client(self, guild: discord.Guild) -> Optional[discord.VoiceClient]:
        """音楽状態かギルド接続のうち、生きている VoiceClient を返す。"""
        # 音楽側が握っている接続を優先する（ミキサーと同じクライアント）
        state = self._music_state(guild.id)
        # 音楽の VoiceClient
        music_client = getattr(state, "voice_client", None) if state is not None else None
        # 接続中ならそれを使う
        if music_client is not None and music_client.is_connected():
            # ミキサーの再生先
            return music_client
        # 読み上げだけが接続している場合
        client = guild.voice_client
        # 接続中ならそれを使う
        if client is not None and client.is_connected():
            # ギルドの現在接続
            return client
        # 未接続
        return None

    def _music_blocks_channel_change(
        self,
        guild: discord.Guild,
        target_channel_id: int,
    ) -> Optional[str]:
        """別 VC で音楽が生きているなら移動拒否の文言を返す。"""
        # 今の接続
        client = self._active_voice_client(guild)
        # 未接続、または既に目的の VC なら移動しない
        if client is None or client.channel is None or client.channel.id == target_channel_id:
            # ブロックなし
            return None
        # 音楽の状態
        state = self._music_state(guild.id)
        # 再生・キュー・一時停止・退出待ちは接続を動かさない
        held = self._music_occupies_voice(guild.id) or (
            state is not None
            and (
                state.is_paused
                or state.current_track is not None
                or state.leave_after_queue_end
            )
        )
        # 音楽が掴んでいなければ移動してよい
        if not held:
            # ブロックなし
            return None
        # ミキサーごと別チャンネルへ連れていかない
        return (
            f"❌ 音楽が {client.channel.mention} に接続中です。"
            "読み上げは同じ VC のミキサーに載るので、そのチャンネルに入ってから実行してください。"
        )

    async def _deafen_like_music(self, guild: discord.Guild) -> None:
        """音楽と同じサーバー側スピーカーミュートを適用する。"""
        # MusicCog を取得する
        music_cog = self.bot.get_cog(_MUSIC_COG_NAME)
        # ヘルパーが無ければ何もしない
        if music_cog is None or not hasattr(music_cog, "_apply_server_deafen"):
            # 早期リターン
            return
        # 緑アイコンの deafen
        await music_cog._apply_server_deafen(guild)

    async def _connect_tts_voice(
        self,
        guild: discord.Guild,
        channel: discord.abc.Connectable,
    ) -> Optional[str]:
        """TTS 用に VC へ接続する。成功時は None。読み上げチャンネル設定は変えない。"""
        # 相方ボットが同じ VC にいる間は接続しない
        block_msg = self._partner_voice_block_message(guild.id, channel.id)
        # 拒否文言があれば返す
        if block_msg:
            # ユーザーへ返す
            return block_msg
        # 音楽が別 VC を掴んでいる間は移動しない
        held_msg = self._music_blocks_channel_change(guild, channel.id)
        # 拒否文言があれば返す
        if held_msg:
            # ミキサーの接続を維持する
            return held_msg
        # 既存接続
        client = self._active_voice_client(guild)
        try:
            # 未接続なら新規参加。自己deafはせず、直後にサーバー側 mute
            if client is None:
                # 新規接続
                await channel.connect(self_deaf=False)
            # 別 VC で音楽が掴んでいなければ移動する
            elif client.channel is None or client.channel.id != channel.id:
                # 既存 VoiceClient を移動する（再生中ミキサーは上で拒否済み）
                await client.move_to(channel)
            else:
                # 同じ VC。ミキサーの play は止めない
                return None
            # 接続後に音楽と同じ deafen を掛ける
            await self._deafen_like_music(guild)
        except Exception as exc:
            # 接続失敗を文言にする
            return f"❌ 接続失敗: `{exc}`"
        # 成功
        return None

    @staticmethod
    def _music_mixer_is_live(music_cog, music_state) -> bool:
        """MusicCog のミキサーが VoiceClient で実際に再生され続けているか。"""
        # 判定ヘルパーが無い旧 MusicCog ではソース有無で代用する
        checker = getattr(music_cog, "_is_mixer_alive", None)
        if checker is None:
            return music_state.mixer.has_sources()
        return checker(music_state)

    async def _remove_tts_sources_only(self, guild_id: int) -> None:
        """ミキサー上の TTS ソースだけを除去する（music は残す）。"""
        # MusicCog を取得する
        music_cog: Optional[MusicCog] = self.bot.get_cog(_MUSIC_COG_NAME)
        # 未ロードなら何もしない
        if music_cog is None:
            # 早期リターン
            return
        # ギルド状態を取得する
        music_state = None
        # 既存状態 API を優先する
        if hasattr(music_cog, "get_existing_guild_state"):
            # 既存のみ
            music_state = music_cog.get_existing_guild_state(guild_id)
        elif hasattr(music_cog, "_get_guild_state"):
            # フォールバック
            music_state = music_cog._get_guild_state(guild_id)
        # ミキサーが無ければ終了
        if not music_state or not getattr(music_state, "mixer", None):
            # 除去対象なし
            return
        # TTS ソース名を列挙する（ミキサーのロック付き API を使う）
        tts_sources = [
            name
            for name in music_state.mixer.get_source_names()
            if name.startswith("tts_")
        ]
        # 各 TTS ソースを除去する
        for name in tts_sources:
            # ソースを削除する
            await music_state.mixer.remove_source(name)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                await self._remove_twitch_guild(member.guild.id)
                self._auto_join_wakeup.set()
            # VC から抜けたら読み上げを規定の無効へ戻す。移動だけでは消さない
            if before.channel is not None and after.channel is None:
                # セッション中の有効化を解除する
                self._disable_speech_readout(member.guild.id)
            # ボット自身の入室処理はここではしない
            return

        guild = member.guild
        if before.channel != after.channel and member.id in self.twitch_user_channels:
            self._auto_join_wakeup.set()
        guild_settings = self._ensure_guild_speech_settings(guild.id)
        # 音楽側が握る接続も含めて、生きている VoiceClient を使う
        voice_client = self._active_voice_client(guild) or guild.voice_client

        # 自動参加: 登録ユーザーがVCに入室したらBotも自動接続
        if member.id in guild_settings.get("auto_join_users", []) and not before.channel and after.channel:
            if not voice_client or not voice_client.is_connected():
                # 相方が同一 VC にいる場合は自動参加しない
                block_msg = self._partner_voice_block_message(guild.id, after.channel.id)
                # ブロック時はログだけ残して接続しない
                if block_msg:
                    # 同居拒否を記録する
                    logging.getLogger(__name__).info(
                        "[TTSCog] autojoin skipped guild=%s channel=%s: partner already in VC",
                        guild.id,
                        after.channel.id,
                    )
                else:
                    try:
                        # 接続時は自己deafせず、直後にサーバー側スピーカーミュートへ
                        await after.channel.connect(self_deaf=False)
                        # MusicCog があればサーバー側 deafen 処理を再利用する
                        music_cog = self.bot.get_cog(_MUSIC_COG_NAME)
                        # MusicCog のヘルパーが使える場合は緑アイコン deafen を適用
                        if music_cog and hasattr(music_cog, "_apply_server_deafen"):
                            # サーバー側スピーカーミュートを適用
                            await music_cog._apply_server_deafen(guild)
                    except Exception as e:
                        logging.getLogger(__name__).error("[TTSCog] 自動参加エラー: %s", e)

        if not voice_client:
            return

        # 自動退出: BotのいるVCに人間がいなくなったら切断（Bot同士残留を防ぐ）
        # voice_client.channel が None の瞬間は before.channel == None と誤一致するため明示ガードする
        if (
            voice_client.channel is not None
            and before.channel == voice_client.channel
            and not voice_channel_has_human(
                voice_client.channel,
                self.bot.user.id if self.bot.user else None,
            )
        ):
            # 音楽が占有中なら VC は維持し、読み上げ設定と TTS だけ消す
            if self._music_occupies_voice(guild.id):
                # TTS ソースのみ除去する
                await self._remove_tts_sources_only(guild.id)
                # 読み上げ対象チャンネル設定をクリアする
                guild_settings["speech_channel_id"] = None
                # 当該ギルドだけを永続化する
                self._save_speech_settings(guild.id)
                # 切断せず終了する
                return
            # VCから切断する
            await voice_client.disconnect()
            # 読み上げ対象チャンネル設定をクリアする
            guild_settings["speech_channel_id"] = None
            # 当該ギルドだけを永続化する
            self._save_speech_settings(guild.id)
            return

    tts_group = app_commands.Group(
        name="tts", description="TTS-related commands.", guild_only=True
    )

    @tts_group.command(name="volume", description="Set TTS volume (0-200%).")
    @app_commands.describe(volume="Volume (integer from 0 to 200).")
    async def tts_volume(self, interaction: discord.Interaction, volume: app_commands.Range[int, 0, 200]):
        guild_settings = self._ensure_guild_speech_settings(interaction.guild.id)
        float_volume = volume / 100.0
        guild_settings['volume'] = float_volume
        # 当該ギルドの音量だけを保存する
        self._save_speech_settings(interaction.guild.id)

        voice_client = interaction.guild.voice_client
        if voice_client and voice_client.is_playing():
            # 空の GuildState を新規生成しないよう既存状態のみ参照する
            music_state = self._music_state(interaction.guild.id)
            if music_state and music_state.mixer:
                tts_sources = [
                    name
                    for name in music_state.mixer.get_source_names()
                    if name.startswith("tts_")
                ]
                for name in tts_sources:
                    await music_state.mixer.set_volume(name, float_volume)
            elif isinstance(voice_client.source, discord.PCMVolumeTransformer):
                voice_client.source.volume = float_volume

        await interaction.response.send_message(f"🔊 TTSの音量を **{volume}%** に設定しました。")

    @tts_group.command(name="join", description="Join your voice channel for TTS.")
    async def tts_join(self, interaction: discord.Interaction):
        # 実行者が VC にいることを確認する
        if not interaction.user.voice or not interaction.user.voice.channel:
            # 未接続は拒否する
            return await interaction.response.send_message(
                "❌ ボイスチャンネルに接続してから実行してください。",
                ephemeral=True,
            )
        # 参加先
        channel = interaction.user.voice.channel
        # VC接続はネットワーク待ちで3秒を超えることがあるため、先に応答を確保する。
        await interaction.response.defer(thinking=True)
        # 音楽のミキサー接続を奪わずに参加する
        error = await self._connect_tts_voice(interaction.guild, channel)
        # 拒否・失敗は ephemeral
        if error:
            # 接続しない
            return await interaction.followup.send(error, ephemeral=True)
        # 規定は無効。参加中だけこのチャンネルの読み上げを上書きで有効にする
        guild_settings = self._ensure_guild_speech_settings(interaction.guild.id)
        # コマンドを打ったチャンネルを読み上げ対象にする
        guild_settings["speech_channel_id"] = interaction.channel.id
        # 退出時に消すため、今の有効化も保存する
        self._save_speech_settings(interaction.guild.id)
        # チャンネル読み上げは VC 在籍中だけ。/say は同じ接続のミキサーに重ねる
        linked = await self._add_twitch_listener(interaction.guild.id, interaction.user.id)
        self._auto_join_paused.setdefault(interaction.guild.id, set()).discard(interaction.user.id)
        self._auto_join_wakeup.set()
        detail = (
            " Twitchコメント読み上げも開始します。"
            if linked else " Twitch未連携のため、Discordチャンネル読み上げのみ有効です。"
        )
        await interaction.followup.send(
            f"🔊 {channel.mention} に接続しました。"
            "このチャンネルの読み上げを、VC を出るまで有効にします。"
            "音楽再生中は同じミキサーに重ねます。" + detail
        )

    @app_commands.command(
        name="tts_setting",
        description="Link a Discord user to one or more Twitch channels.",
    )
    @app_commands.describe(
        user_id="Discord user ID to link.",
        twitch="Twitch URL or channel name; comma-separated for multiple channels.",
    )
    async def tts_setting(
        self,
        interaction: discord.Interaction,
        user_id: str,
        twitch: str,
    ):
        try:
            target_id = int(user_id.strip().strip("<@!>"))
            if target_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            return await interaction.response.send_message(
                "❌ DiscordユーザーIDは数値で入力してください。", ephemeral=True
            )
        if target_id != interaction.user.id and not interaction.user.guild_permissions.manage_guild:
            return await interaction.response.send_message(
                "他のユーザーの連携を設定するにはサーバー管理権限が必要です。",
                ephemeral=True,
            )
        try:
            channels = _parse_twitch_channels(twitch)
        except ValueError as exc:
            return await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
        await interaction.response.defer(ephemeral=True)
        old = self.twitch_user_channels.get(target_id)
        self.twitch_user_channels[target_id] = channels
        try:
            await self._save_twitch_users()
        except Exception as exc:
            if old is None:
                self.twitch_user_channels.pop(target_id, None)
            else:
                self.twitch_user_channels[target_id] = old
            logging.getLogger(__name__).exception("Failed to save Twitch account link")
            return await interaction.followup.send(f"❌ DB保存に失敗しました: {exc}")
        # Update an active session immediately without waiting for a restart.
        for speaker in self._twitch_speakers.values():
            if target_id in speaker.listeners:
                speaker.add_listener(target_id, channels)
        await self._refresh_twitch_routes()
        self._auto_join_wakeup.set()
        links = ", ".join(f"`#{channel}`" for channel in channels)
        await interaction.followup.send(
            f"✅ <@{target_id}> とTwitchを連携してDBに保存しました: {links}\n"
            "配信を開始してVCに入ると、読み上げへ自動参加します。"
        )

    @tts_group.command(name="autojoin", description="Show or change auto-join when your Twitch stream starts.")
    @app_commands.describe(enabled="true to enable; false to disable. Leave empty to show the current setting.")
    async def tts_autojoin(self, interaction: discord.Interaction, enabled: Optional[bool] = None):
        if enabled is None:
            state = "ON" if self.auto_join_on_stream else "OFF"
            return await interaction.response.send_message(
                f"配信開始時のVC自動参加は **{state}** です。", ephemeral=True
            )
        if not interaction.user.guild_permissions.manage_guild:
            return await interaction.response.send_message(
                "自動参加設定の変更はサーバー管理者のみ行えます。", ephemeral=True
            )
        try:
            await self._save_tts_autojoin(enabled)
        except Exception as exc:
            logging.getLogger(__name__).exception("Failed to save Twitch auto-join setting")
            return await interaction.response.send_message(f"❌ DB保存に失敗しました: {exc}", ephemeral=True)
        self.auto_join_on_stream = enabled
        self._auto_join_wakeup.set()
        state = "ON" if enabled else "OFF"
        await interaction.response.send_message(
            f"配信開始時のVC自動参加を **{state}** にしました（Bot全体）。"
        )

    @tts_group.command(name="stop", description="Stop one linked Twitch read-aloud in this server.")
    @app_commands.describe(user="Whose Twitch read-aloud to stop; defaults to you.")
    async def tts_stop(self, interaction: discord.Interaction, user: Optional[discord.Member] = None):
        guild = interaction.guild
        if guild is None:
            return await interaction.response.send_message("サーバー内で実行してください。", ephemeral=True)
        target = user or interaction.user
        if target.id != interaction.user.id and not interaction.user.guild_permissions.manage_guild:
            return await interaction.response.send_message("他の人の読み上げを止める権限がありません。", ephemeral=True)
        removed = await self._remove_twitch_listener(guild.id, target.id)
        if not removed:
            return await interaction.response.send_message("その人のTwitchコメントは読み上げていません。", ephemeral=True)
        self._auto_join_paused.setdefault(guild.id, set()).add(target.id)
        speaker = self._twitch_speakers.get(guild.id)
        if speaker is None:
            self._disable_speech_readout(guild.id)
            if guild.voice_client:
                if self._music_occupies_voice(guild.id):
                    await self._remove_tts_sources_only(guild.id)
                else:
                    await guild.voice_client.disconnect()
        await interaction.response.send_message(f"⏹ {target.mention} のTwitch読み上げを停止しました。")

    @tts_group.command(name="leave", description="Stop all Twitch read-alouds and leave the voice channel.")
    async def tts_leave(self, interaction: discord.Interaction):
        guild = interaction.guild
        if guild is None:
            return await interaction.response.send_message("サーバー内で実行してください。", ephemeral=True)
        speaker = self._twitch_speakers.get(guild.id)
        if speaker is not None:
            self._auto_join_paused.setdefault(guild.id, set()).update(speaker.listeners)
        removed, _ = await self._remove_twitch_guild(guild.id)
        self._disable_speech_readout(guild.id)
        if guild.voice_client:
            if self._music_occupies_voice(guild.id):
                await self._remove_tts_sources_only(guild.id)
            else:
                await guild.voice_client.disconnect()
        await interaction.response.send_message(
            "👋 Twitch読み上げを停止してVCから退出しました。" if removed
            else "👋 VCから退出しました。"
        )

    @tts_group.command(name="status", description="Show Twitch read-aloud status in this server.")
    async def tts_status(self, interaction: discord.Interaction):
        guild = interaction.guild
        speaker = self._twitch_speakers.get(guild.id) if guild else None
        if speaker is None:
            return await interaction.response.send_message("Twitch読み上げは停止中です。", ephemeral=True)
        lines = [f"VC: {guild.voice_client.channel.mention if guild.voice_client else '未接続'}",
                 f"待機中: {speaker.queue_size}件"]
        for user_id, channels in speaker.listeners.items():
            lines.append(f"・<@{user_id}> " + ", ".join(f"`#{c}`" for c in channels))
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @tts_group.command(name="skip", description="Stop current Twitch TTS and discard its queued messages.")
    async def tts_skip(self, interaction: discord.Interaction):
        guild = interaction.guild
        speaker = self._twitch_speakers.get(guild.id) if guild else None
        if speaker is None:
            return await interaction.response.send_message("Twitch読み上げは停止中です。", ephemeral=True)
        discarded = speaker.clear()
        voice = guild.voice_client if guild else None
        music_cog = self.bot.get_cog(_MUSIC_COG_NAME)
        music_state = music_cog.get_existing_guild_state(guild.id) if music_cog and hasattr(music_cog, "get_existing_guild_state") else None
        if music_state and music_state.mixer:
            for name in music_state.mixer.get_source_names():
                if name.startswith("tts_"):
                    await music_state.mixer.remove_source(name)
        elif voice and voice.is_playing() and isinstance(voice.source, (TTSAudioSource, discord.PCMVolumeTransformer)):
            voice.stop()
        await interaction.response.send_message(f"⏭ 読み上げをスキップしました（待機 {discarded} 件破棄）。")

    speech_group = app_commands.Group(name="speech", description="Text channel read-aloud commands.")

    @speech_group.command(name="enable", description="Enable message read-aloud for this channel.")
    async def enable_speech(self, interaction: discord.Interaction):
        if not interaction.user.voice or not interaction.user.voice.channel:
            return await interaction.response.send_message("❌ ボイスチャンネルに接続してから実行してください。", ephemeral=True)
        
        vc = interaction.user.voice.channel
        # VC 接続はネットワーク待ちで 3 秒を超えることがあるため、先に応答を確保する
        await interaction.response.defer(thinking=True)
        # 音楽ミキサーの接続を維持したまま参加する
        error = await self._connect_tts_voice(interaction.guild, vc)
        # 拒否・失敗は ephemeral
        if error:
            # 読み上げ対象は変えない
            return await interaction.followup.send(error, ephemeral=True)

        guild_settings = self._ensure_guild_speech_settings(interaction.guild.id)
        guild_settings["speech_channel_id"] = interaction.channel.id
        # 当該ギルドの読み上げチャンネルだけを保存する
        self._save_speech_settings(interaction.guild.id)
        embed = discord.Embed(title="🔊 VC読み上げ開始", description=f"対象: {interaction.channel.mention}, {vc.mention}", color=discord.Color.green())
        # defer 済みのため followup で返す
        await interaction.followup.send(embed=embed)

    @speech_group.command(name="disable", description="Disable message read-aloud.")
    async def disable_speech(self, interaction: discord.Interaction):
        guild_settings = self._ensure_guild_speech_settings(interaction.guild.id)
        if guild_settings.get("speech_channel_id") is None:
            return await interaction.response.send_message("ℹ️ 読み上げは無効です。", ephemeral=True)
        
        guild_settings["speech_channel_id"] = None
        # 当該ギルドの無効化だけを保存する
        self._save_speech_settings(interaction.guild.id)
        # 音楽が占有中なら VC 切断せず TTS ソースだけ除去する
        if self._music_occupies_voice(interaction.guild.id):
            # ミキサー上の TTS のみ消す
            await self._remove_tts_sources_only(interaction.guild.id)
        elif interaction.guild.voice_client:
            # 音楽が無ければ従来どおり切断する
            await interaction.guild.voice_client.disconnect()
        await interaction.response.send_message("✅ 読み上げを無効にしました。")

    @speech_group.command(name="skip", description="Skip the current read-aloud.")
    async def skip_speech(self, interaction: discord.Interaction):
        voice_client = interaction.guild.voice_client
        if not voice_client:
            return await interaction.response.send_message("❌ BotがVCにいません。", ephemeral=True)

        skipped = False
        # 空の GuildState を新規生成しないよう既存状態のみ参照する
        music_state = self._music_state(interaction.guild.id)
        if music_state and music_state.mixer:
            tts_sources = [
                name
                for name in music_state.mixer.get_source_names()
                if name.startswith("tts_")
            ]
            if tts_sources:
                for name in tts_sources: await music_state.mixer.remove_source(name)
                skipped = True

        if not skipped and voice_client.is_playing() and isinstance(voice_client.source, (TTSAudioSource, discord.PCMVolumeTransformer)):
            voice_client.stop()
            skipped = True

        await interaction.response.send_message("✅ スキップしました。" if skipped else "❌ スキップ対象がありません。", ephemeral=not skipped)

    autojoin_group = app_commands.Group(name="autojoin", description="Auto-join voice channel commands.")

    @autojoin_group.command(name="enable", description="Auto-join VC when you join.")
    async def enable_auto_join(self, interaction: discord.Interaction):
        guild_settings = self._ensure_guild_speech_settings(interaction.guild.id)
        auto_join_users = guild_settings.setdefault("auto_join_users", [])
        if interaction.user.id in auto_join_users:
            return await interaction.response.send_message("ℹ️ 自動参加は既に有効です。", ephemeral=True)
        auto_join_users.append(interaction.user.id)
        # 当該ギルドの自動参加一覧だけを保存する
        self._save_speech_settings(interaction.guild.id)
        await interaction.response.send_message("✅ 自動参加を有効にしました。")

    @autojoin_group.command(name="disable", description="Disable bot auto-join.")
    async def disable_auto_join(self, interaction: discord.Interaction):
        guild_settings = self._ensure_guild_speech_settings(interaction.guild.id)
        auto_join_users = guild_settings.get("auto_join_users", [])
        if interaction.user.id not in auto_join_users:
            return await interaction.response.send_message("ℹ️ 自動参加は設定されていません。", ephemeral=True)
        auto_join_users.remove(interaction.user.id)
        # 当該ギルドの自動参加解除だけを保存する
        self._save_speech_settings(interaction.guild.id)
        await interaction.response.send_message("✅ 自動参加を解除しました。")

    @app_commands.command(name="say", description="Read text aloud with TTS.")
    @app_commands.describe(text="Text to read aloud.", model_id="Model ID.", style="Style name.", style_weight="Style weight.", speed="Speech speed.")
    async def say(self, interaction: discord.Interaction, text: str, model_id: Optional[int] = None, style: Optional[str] = None, style_weight: Optional[float] = None, speed: Optional[float] = None):
        if not self.config.get('enable_say_command', True):
            return await interaction.response.send_message("読み上げコマンドは無効です。", ephemeral=True)
        # 接続先チャンネルが取れない状態も含めて未接続扱いとする
        voice_client = interaction.guild.voice_client
        if not voice_client or not voice_client.is_connected() or voice_client.channel is None:
            return await self.exception_handler.send_message(interaction, "bot_not_in_voice", ephemeral=True)
        
        lock = self._get_tts_lock(interaction.guild.id)
        if lock.locked():
            return await self.exception_handler.send_message(interaction, "tts_in_progress", ephemeral=True)

        channel_settings = self._get_channel_settings(voice_client.channel.id)
        guild_settings = self._get_guild_speech_settings(interaction.guild.id)

        final_model_id = model_id if model_id is not None else channel_settings["model_id"]
        final_style = style if style is not None else channel_settings["style"]
        final_style_weight = style_weight if style_weight is not None else channel_settings["style_weight"]
        final_speed = speed if speed is not None else channel_settings["speed"]
        final_volume = guild_settings.get("volume", self.default_volume)

        # speed / style_weight の有限値・範囲を検証する（defer 前）
        try:
            # float 化
            final_speed = float(final_speed)
            final_style_weight = float(final_style_weight)
        except (TypeError, ValueError):
            # 不正型
            return await interaction.response.send_message(
                "❌ speed / style_weight が不正です。",
                ephemeral=True,
            )
        # 有限値チェック
        if not math.isfinite(final_speed) or not math.isfinite(final_style_weight):
            return await interaction.response.send_message(
                "❌ speed / style_weight は有限値にしてください。",
                ephemeral=True,
            )
        # ゼロ除算・巨大 length を防ぐ閉区間
        final_speed = max(0.5, min(2.0, final_speed))
        # Style-Bert-VITS2 の既定値（5.0）と整合する範囲（0.0〜20.0）へ制限する
        final_style_weight = max(0.0, min(20.0, final_style_weight))

        # 後続の followup を非公開表示にするため defer 時点で ephemeral=True を指定する
        await interaction.response.defer(ephemeral=True)
        async with lock:
            success = await self._handle_say_logic(interaction.guild, text, final_model_id, final_style, final_style_weight, final_speed, final_volume, interaction)
            if success:
                await interaction.followup.send(f"🔊 読み上げ中: `{text}`", ephemeral=True)

    def _get_tts_lock(self, guild_id: int) -> asyncio.Lock:
        return self.tts_locks.setdefault(guild_id, asyncio.Lock())

    def _load_twitch_users(self) -> None:
        """Load Discord-user-to-Twitch links without overwriting a broken store."""
        try:
            data = self.settings_db.load(NS_TWITCH_USER_CHANNELS)
            if data is None:
                self._twitch_users_loaded_ok = True
                return
            if not isinstance(data, dict):
                return
            loaded: dict[int, tuple[str, ...]] = {}
            for raw_user_id, raw_channels in data.items():
                try:
                    user_id = int(raw_user_id)
                    values = raw_channels if isinstance(raw_channels, list) else [raw_channels]
                    channels = tuple(dict.fromkeys(
                        str(value).strip().lower().lstrip("#")
                        for value in values
                        if isinstance(value, str) and _TWITCH_LOGIN.fullmatch(str(value).strip().lower().lstrip("#"))
                    ))
                except (TypeError, ValueError):
                    continue
                if channels:
                    loaded[user_id] = channels
            self.twitch_user_channels = loaded
            self._twitch_users_loaded_ok = True
        except Exception:
            logging.getLogger(__name__).exception("Could not load Twitch account links")

    def _load_tts_autojoin(self) -> bool:
        try:
            data = self.settings_db.load(NS_TTS_AUTOJOIN_CONFIG)
            if data is None:
                return True
            if isinstance(data, dict) and isinstance(data.get("enabled"), bool):
                return data["enabled"]
        except Exception:
            logging.getLogger(__name__).exception("Could not load Twitch TTS auto-join setting")
        return True

    async def _save_twitch_users(self) -> None:
        if not self._twitch_users_loaded_ok:
            raise RuntimeError("Twitch account links could not be loaded; refusing to overwrite them")
        data = {str(user_id): list(channels)
                for user_id, channels in self.twitch_user_channels.items()}
        await asyncio.to_thread(self.settings_db.save, NS_TWITCH_USER_CHANNELS, data)

    async def _save_tts_autojoin(self, enabled: bool) -> None:
        await asyncio.to_thread(
            self.settings_db.save, NS_TTS_AUTOJOIN_CONFIG, {"enabled": bool(enabled)}
        )

    def _speaker_for_guild(self, guild_id: int) -> TwitchGuildSpeaker:
        speaker = self._twitch_speakers.get(guild_id)
        if speaker is None:
            def get_voice_client():
                guild = self.bot.get_guild(guild_id)
                # 音楽ミキサー側の接続も拾い、読み上げキューが誤って捨てられないようにする
                return self._active_voice_client(guild) if guild is not None else None
            speaker = TwitchGuildSpeaker(
                guild_id, get_voice_client,
                lambda text: self._speak_twitch_text(guild_id, text),
            )
            self._twitch_speakers[guild_id] = speaker
        return speaker

    async def _add_twitch_listener(self, guild_id: int, user_id: int) -> bool:
        channels = self.twitch_user_channels.get(user_id)
        if not channels:
            return False
        self._speaker_for_guild(guild_id).add_listener(user_id, channels)
        await self._refresh_twitch_routes()
        return True

    async def _remove_twitch_listener(self, guild_id: int, user_id: int) -> bool:
        speaker = self._twitch_speakers.get(guild_id)
        if speaker is None or not speaker.remove_listener(user_id):
            return False
        if not speaker.listeners:
            await speaker.close()
            self._twitch_speakers.pop(guild_id, None)
        await self._refresh_twitch_routes()
        return True

    async def _remove_twitch_guild(self, guild_id: int) -> tuple[int, Optional[TwitchGuildSpeaker]]:
        speaker = self._twitch_speakers.pop(guild_id, None)
        if speaker is None:
            return 0, None
        user_ids = list(speaker.listeners)
        await speaker.close()
        await self._refresh_twitch_routes()
        return len(user_ids), speaker

    async def _refresh_twitch_routes(self) -> None:
        routes: dict[str, set[int]] = defaultdict(set)
        for guild_id, speaker in self._twitch_speakers.items():
            for channel in speaker.channels:
                routes[channel].add(guild_id)
        channels = frozenset(routes)
        task = self._twitch_client_task
        if task is not None and not task.done() and channels == self._twitch_channels:
            self._twitch_routes = dict(routes)
            return
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._twitch_routes = dict(routes)
        self._twitch_channels = channels
        self._twitch_client_task = None
        if channels:
            client = TwitchChatClient(sorted(channels), self._on_twitch_message)
            self._twitch_client_task = asyncio.create_task(
                client.run_forever(), name="twitch-chat-irc"
            )

    def _on_twitch_message(self, message: ChatMessage) -> None:
        for guild_id in tuple(self._twitch_routes.get(message.channel, ())):
            speaker = self._twitch_speakers.get(guild_id)
            if speaker is not None:
                speaker.handle_chat(message)

    async def _speak_twitch_text(self, guild_id: int, text: str) -> None:
        guild = self.bot.get_guild(guild_id)
        voice = self._active_voice_client(guild) if guild is not None else None
        if (
            guild is None
            or voice is None
            or not voice.is_connected()
            or voice.channel is None
        ):
            return
        channel_settings = self._get_channel_settings(voice.channel.id)
        guild_settings = self._get_guild_speech_settings(guild_id)
        loop = asyncio.get_running_loop()
        finished: asyncio.Future[None] = loop.create_future()

        def on_cleanup() -> None:
            def resolve() -> None:
                if not finished.done():
                    finished.set_result(None)
            loop.call_soon_threadsafe(resolve)

        async with self._get_tts_lock(guild_id):
            started = await self._handle_say_logic(
                guild, text, channel_settings["model_id"], channel_settings["style"],
                channel_settings["style_weight"], channel_settings["speed"],
                guild_settings.get("volume", self.default_volume),
                on_completed=on_cleanup,
            )
            if started:
                try:
                    await asyncio.wait_for(finished, timeout=120)
                except asyncio.TimeoutError:
                    logging.getLogger(__name__).warning(
                        "Twitch TTS playback completion timed out (guild=%s)", guild_id
                    )
        if not finished.done():
            finished.cancel()

    async def _twitch_live_loop(self) -> None:
        while True:
            self._auto_join_wakeup.clear()
            try:
                await self._auto_join_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.getLogger(__name__).exception("Twitch auto-join check failed")
            # 読み上げセッション中に IRC タスクが死んでいたら張り直す
            try:
                await self._refresh_twitch_routes()
            except Exception:
                logging.getLogger(__name__).exception("Twitch IRC watchdog failed")
            try:
                await asyncio.wait_for(self._auto_join_wakeup.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass

    async def _auto_join_tick(self) -> None:
        if not self.auto_join_on_stream:
            self._live_channels = None
            return
        logins = sorted({channel for channels in self.twitch_user_channels.values()
                         for channel in channels})
        if not logins:
            self._live_channels = None
            return
        try:
            live = await self._live_checker.live_logins(logins)
        except TwitchLiveError as exc:
            # A failed status query must preserve the last known state.
            logging.getLogger(__name__).warning("Could not query Twitch live status: %s", exc)
            return
        newly_live = live if self._live_channels is None else live - self._live_channels
        self._live_channels = live
        for guild in tuple(self.bot.guilds):
            if guild.unavailable:
                continue
            await self._auto_join_guild(guild, live, newly_live)

    async def _auto_join_guild(
        self, guild: discord.Guild, live: set[str], newly_live: set[str]
    ) -> None:
        registered = self.twitch_user_channels
        paused = self._auto_join_paused.setdefault(guild.id, set())
        in_voice = {user_id for channel in guild.voice_channels for user_id in channel.voice_states}
        for user_id in tuple(paused):
            channels = registered.get(user_id, ())
            if user_id not in in_voice or not any(channel in live for channel in channels):
                paused.discard(user_id)

        groups: list[tuple[discord.VoiceChannel, tuple[int, ...]]] = []
        for channel in guild.voice_channels:
            members = tuple(user_id for user_id in channel.voice_states
                            if user_id in registered and user_id not in paused)
            if members and any(
                twitch in live for user_id in members for twitch in registered[user_id]
            ):
                groups.append((channel, members))
        vc = self._active_voice_client(guild)
        if vc is not None:
            groups = [group for group in groups if vc.channel and group[0].id == vc.channel.id]
        elif groups:
            fresh = [group for group in groups if any(
                twitch in newly_live for user_id in group[1] for twitch in registered[user_id]
            )]
            groups = sorted(fresh or groups, key=lambda group: (-len(group[1]), group[0].id))
        if not groups:
            return
        channel, member_ids = groups[0]
        speaker = self._twitch_speakers.get(guild.id)
        candidates = tuple(user_id for user_id in member_ids
                           if speaker is None or user_id not in speaker.listeners)
        if not candidates:
            return
        if vc is None:
            error = await self._connect_tts_voice(guild, channel)
            if error:
                logging.getLogger(__name__).warning("Twitch auto-join skipped: %s", error)
                return
        speaker = self._speaker_for_guild(guild.id)
        names: list[str] = []
        for user_id in candidates:
            speaker.add_listener(user_id, registered[user_id])
            member = guild.get_member(user_id)
            name = member.display_name if member else registered[user_id][0]
            name = re.sub(r"<a?:[^:]{1,32}:\d+>", "", name)
            name = re.sub("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]", "", name)
            name = re.sub(r"\s+", " ", name).strip().removesuffix("さん") or registered[user_id][0]
            names.append(name[:40])
        speaker.enqueue_announcement(
            "と".join(f"{name}さん" for name in names)
            + "のツイッチコメント読み上げを開始しました"
        )
        await self._refresh_twitch_routes()

    def _load_dictionary(self):
        # 毎回ロード前に未成功扱いへ戻す
        self._dictionary_loaded_ok = False
        try:
            # SettingsDB から読み上げ辞書を取る
            dictionary_data = self.settings_db.load(NS_SPEECH_DICTIONARY)
            # 未設定は空として成功扱い
            if dictionary_data is None:
                # メモリを空にする
                self.speech_dictionary = {}
                # 空でもロード成功とする
                self._dictionary_loaded_ok = True
                # 早期リターン
                return
            # ギルド ID ごとの辞書だけを受け入れ、旧来のフラット形式は破棄する
            if self._is_guild_scoped_dictionary(dictionary_data):
                self.speech_dictionary = dictionary_data
                # 正常読み込み完了
                self._dictionary_loaded_ok = True
                logging.getLogger(__name__).info(
                    "[TTSCog] 読み上げ辞書を読み込みました: %dギルド",
                    len(self.speech_dictionary),
                )
            else:
                # 不正形式はメモリ破棄しつつ DB 上書きは禁止
                self.speech_dictionary = {}
                logging.getLogger(__name__).warning(
                    "[TTSCog] 旧形式または不正形式の読み上げ辞書を破棄しました（保存無効）。"
                )
        except Exception as e:
            logging.getLogger(__name__).error("[TTSCog] 辞書読み込みエラー: %s", e)
            # 失敗時は空メモリのまま loaded_ok=False
            self.speech_dictionary = {}

    def _save_dictionary(self, guild_id: Optional[int] = None):
        # ロード失敗時は DB を触らない
        if not self._dictionary_loaded_ok:
            # スキップを明示する
            logging.getLogger(__name__).warning(
                "[TTSCog] 読み上げ辞書が未ロードのため保存をスキップします"
            )
            # 終了
            return
        try:
            # 単一ギルド更新は他ギルドを巻き込む全置換を避ける
            if guild_id is not None:
                # 永続化キーは文字列ギルド ID
                guild_key = str(guild_id)
                # 対象ギルドの辞書だけを渡す
                guild_data = self.speech_dictionary.get(guild_key, {})
                # save_guild で当該ギルドのみ upsert する
                self.settings_db.save_guild(
                    NS_SPEECH_DICTIONARY, guild_id, guild_data
                )
            else:
                # unload 等の全体保存パス
                self.settings_db.save(NS_SPEECH_DICTIONARY, self.speech_dictionary)
        except Exception as e:
            logging.getLogger(__name__).error("[TTSCog] 辞書保存エラー: %s", e)

    @staticmethod
    def _is_guild_scoped_dictionary(dictionary_data: Any) -> bool:
        """辞書データがギルド単位の JSON 形式か判定する。"""
        # 最上位はギルド ID をキーにした辞書でなければならない
        if not isinstance(dictionary_data, dict):
            return False
        # 全ギルドの単語・読み方が文字列ペアか確認する
        return all(
            str(guild_id).isdigit()
            and isinstance(entries, dict)
            and all(
                isinstance(word, str) and isinstance(reading, str)
                for word, reading in entries.items()
            )
            for guild_id, entries in dictionary_data.items()
        )

    def _get_guild_dictionary(self, guild_id: int, *, create: bool = False) -> Dict[str, str]:
        """指定ギルド専用の読み上げ辞書を返す。"""
        # JSON のキー形式に合わせてギルド ID を文字列化する
        guild_id_key = str(guild_id)
        # 変更時だけ空エントリを作る
        if create:
            # 未登録なら空辞書を載せる
            return self.speech_dictionary.setdefault(guild_id_key, {})
        # 参照時は作らず、無ければ空を返す
        existing = self.speech_dictionary.get(guild_id_key)
        # 既存があればそれを返す
        if isinstance(existing, dict):
            # 読み取り用
            return existing
        # 未登録ギルド
        return {}

    async def _get_interaction_dictionary(
        self,
        interaction: discord.Interaction,
        *,
        create: bool = False,
    ) -> Optional[Dict[str, str]]:
        """辞書コマンドの実行ギルドを検証して辞書を返す。"""
        # DM にはギルド固有の辞書がないため実行を拒否する
        if interaction.guild is None:
            await interaction.response.send_message(
                "❌ 読み上げ辞書コマンドはサーバー内でのみ使用できます。",
                ephemeral=True,
            )
            return None
        # 実行元ギルドだけの辞書を返して他ギルドの辞書を分離する
        return self._get_guild_dictionary(interaction.guild.id, create=create)

    def _apply_dictionary(self, guild_id: int, text: str) -> str:
        """指定ギルドの辞書を読み上げテキストへ適用する。"""
        # 現在のギルドに登録された単語だけを置換対象にする
        guild_dictionary = self._get_guild_dictionary(guild_id)
        if not guild_dictionary:
            return text
        # キャッシュキー
        cache_key = str(guild_id)
        # コンパイル済みがあれば再利用
        cached = self._dictionary_patterns.get(cache_key)
        if cached is None:
            # 空文字キーは全文字間へ挿入されてしまうため除外し、長い単語優先で並べる
            sorted_words = sorted(
                (word for word in guild_dictionary.keys() if word),
                key=len,
                reverse=True,
            )
            # 有効な単語が無ければそのまま返す
            if not sorted_words:
                return text
            # 単一パスの正規表現で置換し、置換後テキストが別エントリで再置換される連鎖を防ぐ
            cached = re.compile("|".join(re.escape(word) for word in sorted_words))
            # 辞書変更まで保持
            self._dictionary_patterns[cache_key] = cached
        # 一致した単語を対応する読み方へ置換する
        return cached.sub(lambda match: guild_dictionary[match.group(0)], text)

    dictionary_group = app_commands.Group(name="dictionary", description="Manage the read-aloud dictionary.")

    @dictionary_group.command(name="add", description="Add a word to the read-aloud dictionary.")
    @app_commands.describe(word="Word to register.", reading="How to read it.")
    async def add_dictionary(self, interaction: discord.Interaction, word: str, reading: str):
        dictionary = await self._get_interaction_dictionary(interaction, create=True)
        if dictionary is None:
            return
        # 空文字・空白のみの単語登録は置換暴走の原因になるため拒否する
        if not word or not word.strip():
            return await interaction.response.send_message(
                "❌ 単語は空文字や空白のみにはできません。",
                ephemeral=True,
            )
        is_update = word in dictionary
        # 件数・長さ上限
        if (not is_update) and len(dictionary) >= 1000:
            return await interaction.response.send_message(
                "❌ 辞書は 1000 件までです。",
                ephemeral=True,
            )
        if len(word) > 64 or len(reading) > 64:
            return await interaction.response.send_message(
                "❌ 単語と読みは 64 文字までです。",
                ephemeral=True,
            )
        old_reading = dictionary.get(word)
        dictionary[word] = reading
        # コンパイル済みパターンを捨てる
        self._dictionary_patterns.pop(str(interaction.guild.id), None)
        # 当該ギルドの辞書だけを保存する
        self._save_dictionary(interaction.guild.id)
        
        embed = discord.Embed(title=f"📖 辞書を{'更新' if is_update else '追加'}しました", color=discord.Color.blue() if is_update else discord.Color.green())
        embed.add_field(name="単語", value=f"`{word}`", inline=False)
        if is_update: embed.add_field(name="変更前", value=f"`{old_reading}`", inline=True)
        embed.add_field(name="読み方", value=f"`{reading}`", inline=True)
        await interaction.response.send_message(embed=embed)

    @dictionary_group.command(name="remove", description="Remove a word from the read-aloud dictionary.")
    @app_commands.describe(word="Word to remove.")
    async def remove_dictionary(self, interaction: discord.Interaction, word: str):
        dictionary = await self._get_interaction_dictionary(interaction, create=True)
        if dictionary is None:
            return
        if word not in dictionary:
            return await interaction.response.send_message(f"❌ `{word}` は辞書にありません。", ephemeral=True)
        
        reading = dictionary.pop(word)
        # コンパイル済みパターンを捨てる
        self._dictionary_patterns.pop(str(interaction.guild.id), None)
        # 当該ギルドの辞書削除だけを保存する
        self._save_dictionary(interaction.guild.id)
        embed = discord.Embed(title="📖 辞書から削除しました", color=discord.Color.orange())
        embed.add_field(name="単語", value=f"`{word}`", inline=True).add_field(name="読み方", value=f"`{reading}`", inline=True)
        await interaction.response.send_message(embed=embed)

    @staticmethod
    def _format_dictionary_embed_description(entries: List[tuple[str, str]], max_chars: int = 3900) -> str:
        """Discord Embed description の上限（4096文字）を超えないよう一覧を整形する。"""
        # 出力する行リスト
        lines: List[str] = []
        # 現在の合計文字数
        total_len = 0
        # 収まりきらなかった件数
        omitted = 0
        # 順に1行ずつ追加する
        for idx, (word, reading) in enumerate(entries):
            # 1エントリの表示行を組み立てる
            line = f"`{word}` → `{reading}`"
            # 改行分を含めた追加文字数
            added_len = len(line) + (1 if lines else 0)
            # 上限を超える場合は残り件数を記録して打ち切る
            if total_len + added_len > max_chars:
                omitted = len(entries) - idx
                break
            # 行を追加する
            lines.append(line)
            # 合計文字数を更新する
            total_len += added_len
        # 省略が発生した場合は件数を末尾に明記する
        if omitted > 0:
            lines.append(f"...ほか {omitted} 件（`/dictionary search` で絞り込んでください）")
        # 改行で連結して返す
        return "\n".join(lines)

    @dictionary_group.command(name="list", description="List registered dictionary entries.")
    async def list_dictionary(self, interaction: discord.Interaction):
        dictionary = await self._get_interaction_dictionary(interaction)
        if dictionary is None:
            return
        if not dictionary:
            return await interaction.response.send_message("📖 辞書は空です。", ephemeral=True)
        
        # Embed の 4096 文字制限を超えないように整形する
        description = self._format_dictionary_embed_description(sorted(dictionary.items()))
        embed = discord.Embed(title="📖 読み上げ辞書", description=description, color=discord.Color.blue())
        await interaction.response.send_message(embed=embed)

    @dictionary_group.command(name="search", description="Search the dictionary for a word.")
    @app_commands.describe(query="Word to search (partial match).")
    async def search_dictionary(self, interaction: discord.Interaction, query: str):
        dictionary = await self._get_interaction_dictionary(interaction)
        if dictionary is None:
            return
        results = {
            word: reading
            for word, reading in dictionary.items()
            if query.lower() in word.lower()
        }
        if not results:
            return await interaction.response.send_message(f"❌ `{query}` に一致する単語は見つかりませんでした。", ephemeral=True)

        # 最大 25 件かつ Embed 上限内に収める
        description = self._format_dictionary_embed_description(sorted(results.items())[:25])
        embed = discord.Embed(title=f"🔍 検索結果: {query}", description=description, color=discord.Color.blue())
        await interaction.response.send_message(embed=embed)

    async def _handle_say_logic(self, guild: discord.Guild, text: str, model_id: int, style: str, style_weight: float, speed: float, volume: float, interaction: Optional[discord.Interaction] = None, on_completed: Optional[Callable[[], None]] = None) -> bool:
        """TTS音声の再生を制御するメインロジック。音楽再生中はミキサーでオーバーレイする。"""
        voice_client = self._active_voice_client(guild)
        # ボイス接続がなければ再生不可
        if not voice_client or not voice_client.is_connected():
            # defer 済みのインタラクションが放置されないようエラーを返す
            if interaction:
                await interaction.followup.send(
                    "❌ Botがボイスチャンネルに接続していません。",
                    ephemeral=True,
                )
            return False

        # テキストの前処理: URLを省略し、辞書変換を適用
        processed_text = re.sub(r'https?://[\S]+', ' URL省略 ', text)
        converted_text = self._apply_dictionary(guild.id, processed_text)
        # 200文字以上は切り詰め
        if len(converted_text) > 200:
            converted_text = converted_text[:200] + " 以下省略"

        # MusicCogの既存状態のみを確認（音楽未使用ギルドで空状態を作らない）
        music_cog: Optional[MusicCog] = self.bot.get_cog(_MUSIC_COG_NAME)
        music_state = self._music_state(guild.id)

        # 音楽状態が再生中ならMixerの実稼働状態をMusicCog側で検証・復旧してから重ねる。
        # is_playing だけ見て停止済みMixerへ追加するとTTSが読まれず、曲状態も残ってしまう。
        # 一時停止中はオーバーレイせず、積み上げを防ぐ
        if music_state and music_state.voice_client and music_state.voice_client.is_paused():
            # ユーザー操作なら理由を返す
            if interaction:
                await interaction.followup.send(
                    "⏸️ 音楽が一時停止中のため読み上げをスキップしました。再開後にもう一度お試しください。",
                    ephemeral=True,
                )
            # 自動読み上げもスキップ
            return False

        if music_state and (
            music_state.is_playing
            or (music_state.mixer and self._music_mixer_is_live(music_cog, music_state))
        ):
            return await self._overlay_tts_with_mixer(
                guild, converted_text, model_id, style, style_weight, speed, volume,
                interaction, on_completed,
            )

        # それ以外は直接再生（voice_clientから直接play）
        return await self._play_tts_directly(
            guild, converted_text, model_id, style, style_weight, speed, volume,
            interaction, on_completed,
        )

    async def _api_call_to_audio_data(self, text: str, model_id: int, style: str, style_weight: float, speed: float) -> Optional[bytes]:
        # 内製シンセサイザーを優先。失敗時はレガシーHTTP APIにフォールバック
        try:
            # ワーカーは 1 件ずつ直列に処理する（未起動なら起動、モデルも初回に自動ロード）
            return await self.tts_worker.synthesize(
                text=text,
                style=style,
                style_weight=style_weight,
                speed=speed,
                noise_scale=self.config.get('noise_scale', 0.667),
                noise_w=self.config.get('noise_w', 0.8),
                length_scale=self.config.get('length_scale', 1.0),
            )
        except Exception as e:
            logging.getLogger(__name__).error("[TTSCog] 内製TTS処理エラー: %s", e)

        if not self.api_url:
            return None

        endpoint = f"{self.api_url}/voice"
        params = {"text": text, "model_id": model_id, "style": style, "style_weight": style_weight, "speed": speed, "encoding": "wav"}
        try:
            # タイムアウトを設定してメモリリークを防止
            timeout = aiohttp.ClientTimeout(total=30)
            async with self.session.post(endpoint, params=params, timeout=timeout) as response:
                if response.status == 200:
                    audio_data = await response.read()
                    return audio_data
                logging.getLogger(__name__).error(
                    "[TTSCog] 音声生成APIエラー: %s %s", response.status, await response.text()
                )
                return None
        except asyncio.TimeoutError:
            logging.getLogger(__name__).error("[TTSCog] 音声生成APIタイムアウト")
            return None
        except Exception as e:
            logging.getLogger(__name__).error("[TTSCog] 音声生成APIリクエストエラー: %s", e)
            return None

    async def _overlay_tts_with_mixer(self, guild: discord.Guild, text: str, model_id: int, style: str, style_weight: float, speed: float, volume: float, interaction: Optional[discord.Interaction] = None, on_completed: Optional[Callable[[], None]] = None) -> bool:
        music_cog: Optional[MusicCog] = self.bot.get_cog(_MUSIC_COG_NAME)
        if music_cog is None:
            return await self._play_tts_directly(guild, text, model_id, style, style_weight, speed, volume, interaction, on_completed)
        
        wav_data = await self._api_call_to_audio_data(text, model_id, style, style_weight, speed)
        if not wav_data:
            if interaction: await interaction.followup.send("❌ 音声生成に失敗しました。", ephemeral=True)
            return False

        try:
            audio_buffer = io.BytesIO(wav_data)
            tts_source = TTSAudioSource(
                audio_buffer, text=text, guild_id=guild.id,
                on_cleanup=on_completed, pipe=True,
            )
            source_name = f"tts_{uuid.uuid4().hex}"
            added = await music_cog.add_overlay_audio_source(
                guild.id, source_name, tts_source, volume
            )
            if added:
                return True
            # 音楽終了とTTS生成が競合した場合は、生成済み音声を直接再生へ引き継ぐ。
            fallback_client = self._active_voice_client(guild)
            if (
                fallback_client
                and fallback_client.is_connected()
                and not fallback_client.is_playing()
                and not fallback_client.is_paused()
            ):
                # The rejected mixer source never played. Close it without firing the
                # completion hook; the direct fallback owns that hook from here.
                tts_source._on_cleanup = None
                tts_source.cleanup()
                # 直接再生フォールバックの成否を受け取る
                played = self._play_tts_audio_data(guild, text, wav_data, volume, on_completed)
                # フォールバックも失敗した場合は defer 済み応答を完了させる
                if not played and interaction:
                    await interaction.followup.send("❌ 音声の再生に失敗しました。", ephemeral=True)
                return played
            tts_source._on_cleanup = None
            tts_source.cleanup()
            if interaction:
                await interaction.followup.send("❌ 音声の再生に失敗しました。", ephemeral=True)
            return False
        except Exception as e:
            logging.getLogger(__name__).error(f"[TTSCog] ミキサーへのTTS追加エラー: {e}")
            try:
                tts_source.cleanup()
            except Exception:
                pass
            if interaction: await interaction.followup.send("❌ 音声の再生に失敗しました。", ephemeral=True)
            return False

    async def _play_tts_directly(self, guild: discord.Guild, text: str, model_id: int, style: str, style_weight: float, speed: float, volume: float, interaction: Optional[discord.Interaction] = None, on_completed: Optional[Callable[[], None]] = None) -> bool:
        """TTS音声をvoice_clientから直接再生する（音楽非再生時）"""
        voice_client = self._active_voice_client(guild)
        # ボイス接続状態を確認
        if not voice_client or not voice_client.is_connected():
            # defer 済みのインタラクションが放置されないようエラーを返す
            if interaction:
                await interaction.followup.send(
                    "❌ Botがボイスチャンネルに接続していません。",
                    ephemeral=True,
                )
            return False
        # 既に別の音声が再生中の場合はスキップ
        # ※ _handle_say_logicでミキサー再生中はオーバーレイに回されるため、
        #   ここに来る場合はミキサー不在 = voice_client.is_playing()で正しく判定できる
        if voice_client.is_playing():
            # 競合によるスキップもユーザーへ明示する
            if interaction:
                await interaction.followup.send(
                    "❌ 別の音声が再生中のため読み上げできませんでした。",
                    ephemeral=True,
                )
            return False

        wav_data = await self._api_call_to_audio_data(text, model_id, style, style_weight, speed)
        if not wav_data:
            if interaction: await interaction.followup.send("❌ 音声生成に失敗しました。", ephemeral=True)
            return False

        # 直接再生の成否を確認し、失敗時も必ず応答を完了させる
        played = self._play_tts_audio_data(guild, text, wav_data, volume, on_completed)
        if not played and interaction:
            await interaction.followup.send("❌ 音声の再生に失敗しました。", ephemeral=True)
        return played

    def _play_tts_audio_data(self, guild: discord.Guild, text: str, wav_data: bytes, volume: float, on_completed: Optional[Callable[[], None]] = None) -> bool:
        """Play already-generated WAV data directly without synthesizing it again."""
        voice_client = self._active_voice_client(guild)
        if (
            not voice_client
            or not voice_client.is_connected()
            or voice_client.is_playing()
            or voice_client.is_paused()
        ):
            return False

        # 再度接続状態を確認（音声生成中に切断された可能性）
        volume_source = None
        try:
            # BytesIOをメモリ効率的に管理
            audio_buffer = io.BytesIO(wav_data)
            source = TTSAudioSource(
                audio_buffer, text=text, guild_id=guild.id,
                on_cleanup=on_completed, pipe=True,
            )
            volume_source = discord.PCMVolumeTransformer(source, volume=volume)
            
            # 再生完了後のクリーンアップコールバック
            def after_playback(error):
                if error:
                    logging.getLogger(__name__).warning(f"[TTSCog] 再生エラー: {error}")
                # メモリ解放を促進
                gc.collect()
            
            voice_client.play(volume_source, after=after_playback)
            music_cog = self.bot.get_cog(_MUSIC_COG_NAME)
            if music_cog and hasattr(music_cog, "_log_voice_output_route"):
                music_cog._log_voice_output_route(voice_client)
            # wav_dataの参照を明示的に削除
            del wav_data
            return True
        except discord.errors.ClientException as e:
            logging.getLogger(__name__).warning(f"[TTSCog] 再生エラー: {e}")
            try:
                if volume_source:
                    volume_source.cleanup()
            except Exception:
                pass
            return False
        except Exception as e:
            logging.getLogger(__name__).error(f"[TTSCog] TTS再生中の予期しないエラー: {e}")
            try:
                if volume_source:
                    volume_source.cleanup()
            except Exception:
                pass
            return False


async def setup(bot: commands.Bot):
    # TTSセクションが存在しない場合はロードをスキップ
    if 'tts' not in bot.config:
        logging.getLogger("MOMOKA.tts").warning(
            "'tts' section not found in configs/tts_config.yaml (merged config). "
            "TTSCog will not be loaded."
        )
        return
    # enabled フラグが false の場合はCog全体をロードしない（VRAM節約）
    tts_config = bot.config.get('tts', {})
    if not tts_config.get('enabled', True):
        logging.getLogger("MOMOKA.tts").info(
            "TTSCog is disabled in configs/tts_config.yaml (tts.enabled=false). "
            "Skipping TTS model loading to conserve VRAM."
        )
        return
    if not bot.get_cog(_MUSIC_COG_NAME):
        logging.getLogger("MOMOKA.tts").warning("MusicCog is not loaded. TTSCog may not function correctly with music.")
    
    await bot.add_cog(TTSCog(bot))
