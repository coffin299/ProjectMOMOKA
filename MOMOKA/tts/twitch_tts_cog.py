# MALKUTH 専用: Twitch コメント読み上げ Cog。
from __future__ import annotations

import asyncio
import gc
import io
import logging
import re
from collections import defaultdict
from typing import Any, Callable, Dict, List, Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from MOMOKA.generator.tts.worker import (
    acquire_shared_tts_worker,
    preload_shared_tts_if_configured,
    release_shared_tts_worker,
)
from MOMOKA.storage import (
    NS_SPEECH_DICTIONARY,
    NS_SPEECH_SETTINGS,
    NS_TTS_AUTOJOIN_CONFIG,
    NS_TTS_SETTINGS,
    NS_TWITCH_USER_CHANNELS,
    resolve_settings_db,
)
from MOMOKA.tts.twitch_irc import ChatMessage, TwitchChatClient
from MOMOKA.tts.twitch_live import TwitchLiveChecker, TwitchLiveError
from MOMOKA.tts.twitch_parse import TWITCH_LOGIN, parse_twitch_channels
from MOMOKA.tts.twitch_speaker import TwitchGuildSpeaker
from MOMOKA.tts.voice_presence import voice_channel_has_human

try:
    from MOMOKA.music.plugins.audio_mixer import TTSAudioSource
except ImportError:
    TTSAudioSource = None

logger = logging.getLogger(__name__)


def _numeric_setting(config: dict, key: str, default, cast=float):
    """YAML null を既定値として読む。"""
    # 設定値
    value = config.get(key)
    # 未設定は既定
    if value is None:
        return cast(default)
    try:
        # 指定型へ変換する
        return cast(value)
    except (TypeError, ValueError, OverflowError):
        # 不正値は警告して既定へ戻す
        logger.warning(
            "Invalid TTS setting %s=%r; using default %r", key, value, default
        )
        return cast(default)


class TwitchTTSCog(commands.Cog, name="twitch_tts_cog"):
    """Twitch チャット読み上げ専用 Cog（MALKUTH）。"""

    # get_cog 用の正式名
    COG_NAME = "twitch_tts_cog"

    def __init__(self, bot: commands.Bot) -> None:
        # TTSAudioSource が無いと再生できない
        if TTSAudioSource is None:
            raise commands.ExtensionFailed(
                self.qualified_name,
                "必須コンポーネント TTSAudioSource のインポート失敗",
            )
        # Bot 参照
        self.bot = bot
        # tts 設定ブロック
        self.config = bot.config.get("tts", {})
        # 合成設定を組み立てる
        from MOMOKA.generator.tts.synthesizer import SynthesizerConfig

        tts_cfg = SynthesizerConfig(
            model_root=self.config.get("model_root", "models/tts-models"),
            model_name=self.config.get("default_model_dir"),
            dictionary_dir=self.config.get("pyopenjtalk_dict_dir"),
            sample_rate=_numeric_setting(self.config, "sample_rate", 48000, int),
            noise_scale=_numeric_setting(self.config, "noise_scale", 0.667),
            noise_w=_numeric_setting(self.config, "noise_w", 0.8),
            length_scale=_numeric_setting(self.config, "length_scale", 1.0),
            bert_dtype=str(self.config.get("bert_dtype", "fp16")),
        )
        # アイドル終了秒（null は常駐）
        raw_idle = self.config.get("model_idle_unload_seconds", None)
        # YAML の null は None
        if raw_idle is None:
            idle_seconds = None
        else:
            idle_seconds = float(raw_idle)
            # 負値も常駐扱い
            if idle_seconds < 0:
                idle_seconds = None
        # PLANA と同一プロセスの合成ワーカーを共有する
        self.tts_worker = acquire_shared_tts_worker(
            tts_cfg,
            idle_shutdown_seconds=idle_seconds,
        )
        # レガシー HTTP（通常は未使用）
        self.api_url = self.config.get("api_server_url")
        self.api_key = self.config.get("api_key")
        # 既定の話者・スタイル・速度・音量
        self.default_model_id = _numeric_setting(self.config, "default_model_id", 0, int)
        self.default_style = self.config.get("default_style", "Neutral")
        self.default_style_weight = _numeric_setting(
            self.config, "default_style_weight", 5.0
        )
        self.default_speed = _numeric_setting(self.config, "default_speed", 1.0)
        self.default_volume = _numeric_setting(self.config, "default_volume", 1.0)
        # HTTP セッション（ライブ判定用）
        headers = {}
        if self.api_key:
            headers["X-API-KEY"] = self.api_key
        self.session = aiohttp.ClientSession(headers=headers)
        # ギルド単位の読み上げロック
        self.tts_locks: Dict[int, asyncio.Lock] = {}
        # SettingsDB
        self.settings_db = resolve_settings_db(bot)
        # VC チャンネル別モデル設定
        self.channel_settings: Dict[int, Dict] = {}
        self._channel_settings_loaded_ok = False
        self._load_settings()
        # ギルド読み上げ設定（音量）
        self.speech_settings: Dict[str, Dict[str, Any]] = {}
        self._speech_settings_loaded_ok = False
        self._load_speech_settings()
        # 読み上げ辞書
        self.speech_dictionary: Dict[str, Dict[str, str]] = {}
        self._dictionary_loaded_ok = False
        self._dictionary_patterns: Dict[str, Any] = {}
        self._load_dictionary()
        # Discord user ID -> Twitch login 群
        self.twitch_user_channels: Dict[int, tuple[str, ...]] = {}
        self._twitch_users_loaded_ok = False
        self._load_twitch_users()
        # 配信開始時の自動参加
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
        logger.info("TwitchTTSCog loaded (shared Style-Bert-VITS2 worker)")

    async def cog_load(self) -> None:
        """ライブ監視ループを開始する。"""
        # PLANA が先に温めていれば即戻る。未ロードならここで載せる
        await preload_shared_tts_if_configured(self.config, logger)
        # 配信監視
        self._live_monitor_task = asyncio.create_task(
            self._twitch_live_loop(), name="twitch-tts-live-monitor"
        )
        # 小さい辞書の掃除
        self._dict_sweep_task = asyncio.create_task(
            self._sweep_small_dicts_loop(), name="twitch-tts-dict-sweep"
        )

    async def _sweep_small_dicts_loop(self) -> None:
        """空のロックや pause 集合を定期削除する。"""
        while True:
            try:
                # 1 時間おき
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

    def get_active_vc_snapshots(self) -> list:
        """接続中 VC と Twitch 読み上げ状態を返す（GUI 用）。"""
        # 結果行
        rows = []
        # この Bot の VoiceClient を走査する
        for voice_client in list(getattr(self.bot, "voice_clients", []) or []):
            # 切断済みは除外する
            if voice_client is None or not voice_client.is_connected():
                continue
            # ギルドとチャンネル
            guild = getattr(voice_client, "guild", None)
            channel = getattr(voice_client, "channel", None)
            if guild is None:
                continue
            # ギルドの読み上げセッション
            speaker = self._twitch_speakers.get(guild.id)
            # 待機コメント数
            queue_size = int(speaker.queue_size) if speaker is not None else 0
            # 再生中か
            playing = bool(voice_client.is_playing())
            # リスナーがいる・再生中・キューありなら読み上げ中
            reading = bool(
                (speaker is not None and speaker.listeners)
                or playing
                or queue_size > 0
            )
            # GUI 行
            rows.append(
                {
                    "guild_id": guild.id,
                    "guild_name": guild.name,
                    "title": channel.name if channel is not None else None,
                    "paused": bool(voice_client.is_paused()),
                    "queue_size": queue_size,
                    "activity": "twitch_tts" if reading else "voice",
                    "status_text": (
                        "MALKUTH Twitch読み上げ中" if reading else "VC接続中"
                    ),
                }
            )
        return rows

    def purge_user_runtime(self, user_id: int) -> int:
        """メモリ上の Twitch 連携から指定ユーザーを外す。"""
        # 対象がいなければ 0
        if int(user_id) not in self.twitch_user_channels:
            return 0
        # 連携を消す
        self.twitch_user_channels.pop(int(user_id), None)
        # 件数 1
        return 1

    async def cog_unload(self) -> None:
        """監視・IRC・共有ワーカー参照を解放する。"""
        # 掃除タスク
        sweep = getattr(self, "_dict_sweep_task", None)
        if sweep is not None:
            sweep.cancel()
        # 監視と IRC
        tasks = [
            task
            for task in (self._live_monitor_task, self._twitch_client_task)
            if task
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._live_monitor_task = None
        self._twitch_client_task = None
        # ギルド speaker
        for speaker in list(self._twitch_speakers.values()):
            await speaker.close()
        self._twitch_speakers.clear()
        self._twitch_routes.clear()
        # 共有ワーカーの参照を返す
        try:
            await release_shared_tts_worker()
        except Exception as exc:  # noqa: BLE001
            logger.warning("[TwitchTTSCog] TTS ワーカー停止エラー: %s", exc)
        # HTTP セッション
        if self.session and not self.session.closed:
            await self.session.close()
        self.tts_locks.clear()
        gc.collect()
        logger.info("TwitchTTSCog unloaded.")

    def _load_settings(self) -> None:
        """VC チャンネル別 TTS 設定を読む。"""
        self._channel_settings_loaded_ok = False
        try:
            data = self.settings_db.load(NS_TTS_SETTINGS)
            if data is None:
                self.channel_settings = {}
                self._channel_settings_loaded_ok = True
            elif isinstance(data, dict):
                self.channel_settings = {int(k): v for k, v in data.items()}
                self._channel_settings_loaded_ok = True
            else:
                self.channel_settings = {}
        except Exception as exc:
            logger.error("[TwitchTTSCog] モデル設定読み込みエラー: %s", exc)
            self.channel_settings = {}

    def _load_speech_settings(self) -> None:
        """ギルド読み上げ設定（音量）を読む。"""
        self._speech_settings_loaded_ok = False
        try:
            data = self.settings_db.load(NS_SPEECH_SETTINGS)
            if data is None:
                self.speech_settings = {}
                self._speech_settings_loaded_ok = True
            elif isinstance(data, dict):
                self.speech_settings = data
                self._speech_settings_loaded_ok = True
            else:
                self.speech_settings = {}
        except Exception as exc:
            logger.error("[TwitchTTSCog] 読み上げ設定読み込みエラー: %s", exc)
            self.speech_settings = {}

    def _save_speech_settings(self, guild_id: Optional[int] = None) -> None:
        """音量などギルド読み上げ設定を保存する。"""
        if not self._speech_settings_loaded_ok:
            return
        try:
            if guild_id is not None:
                guild_data = self.speech_settings.get(str(guild_id), {})
                self.settings_db.save_guild(NS_SPEECH_SETTINGS, guild_id, guild_data)
            else:
                self.settings_db.save(NS_SPEECH_SETTINGS, self.speech_settings)
        except Exception as exc:
            logger.error("[TwitchTTSCog] 読み上げ設定保存エラー: %s", exc)

    def _get_guild_speech_settings(self, guild_id: int) -> Dict[str, Any]:
        """ギルド読み上げ設定。無ければ既定を返す。"""
        guild_id_str = str(guild_id)
        if guild_id_str not in self.speech_settings:
            return {
                "speech_channel_id": None,
                "auto_join_users": [],
                "enable_notifications": True,
                "volume": self.default_volume,
            }
        self.speech_settings[guild_id_str].setdefault("volume", self.default_volume)
        return self.speech_settings[guild_id_str]

    def _ensure_guild_speech_settings(self, guild_id: int) -> Dict[str, Any]:
        """設定変更時にだけギルドエントリを作る。"""
        guild_id_str = str(guild_id)
        if guild_id_str not in self.speech_settings:
            self.speech_settings[guild_id_str] = {
                "speech_channel_id": None,
                "auto_join_users": [],
                "enable_notifications": True,
                "volume": self.default_volume,
            }
        return self._get_guild_speech_settings(guild_id)

    def _get_channel_settings(self, channel_id: int) -> Dict:
        """VC チャンネルの model/style/speed。"""
        if channel_id not in self.channel_settings:
            return {
                "model_id": self.default_model_id,
                "style": self.default_style,
                "style_weight": self.default_style_weight,
                "speed": self.default_speed,
            }
        return self.channel_settings[channel_id]

    def _active_voice_client(
        self, guild: discord.Guild
    ) -> Optional[discord.VoiceClient]:
        """この Bot の生きている VoiceClient。"""
        client = guild.voice_client
        if client is not None and client.is_connected():
            return client
        return None

    async def _connect_voice(
        self,
        guild: discord.Guild,
        channel: discord.abc.Connectable,
    ) -> Optional[str]:
        """VC へ接続する。成功時は None。PLANA/ARONA との同居は許可する。"""
        # 既存接続
        client = self._active_voice_client(guild)
        try:
            # 未接続なら新規参加
            if client is None:
                await channel.connect(self_deaf=False)
            # 別チャンネルなら移動する
            elif client.channel is None or client.channel.id != channel.id:
                await client.move_to(channel)
            else:
                # 既に同じ VC
                return None
        except Exception as exc:
            return f"❌ 接続失敗: `{exc}`"
        return None

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """自 Bot 退出時の掃除と、空 VC からの退出。"""
        # 自 Bot の移動
        if member.id == self.bot.user.id:
            if before.channel is not None and after.channel is None:
                await self._remove_twitch_guild(member.guild.id)
                self._auto_join_wakeup.set()
            return
        guild = member.guild
        # 連携ユーザーの VC 移動で自動参加を起こす
        if before.channel != after.channel and member.id in self.twitch_user_channels:
            self._auto_join_wakeup.set()
        voice_client = self._active_voice_client(guild)
        if not voice_client:
            return
        # 人間がいなくなったら切断する（他 Bot は人間に数えない）
        if (
            voice_client.channel is not None
            and before.channel == voice_client.channel
            and not voice_channel_has_human(
                voice_client.channel,
                self.bot.user.id if self.bot.user else None,
            )
        ):
            await self._remove_twitch_guild(guild.id)
            await voice_client.disconnect()

    tts_group = app_commands.Group(
        name="tts", description="Twitch chat read-aloud commands.", guild_only=True
    )

    @tts_group.command(name="volume", description="Set Twitch TTS volume (0-200%).")
    @app_commands.describe(volume="Volume (integer from 0 to 200).")
    async def tts_volume(
        self,
        interaction: discord.Interaction,
        volume: app_commands.Range[int, 0, 200],
    ) -> None:
        """ギルドの読み上げ音量を変える。"""
        guild_settings = self._ensure_guild_speech_settings(interaction.guild.id)
        float_volume = volume / 100.0
        guild_settings["volume"] = float_volume
        self._save_speech_settings(interaction.guild.id)
        voice_client = interaction.guild.voice_client
        if (
            voice_client
            and voice_client.is_playing()
            and isinstance(voice_client.source, discord.PCMVolumeTransformer)
        ):
            voice_client.source.volume = float_volume
        await interaction.response.send_message(
            f"🔊 TTSの音量を **{volume}%** に設定しました。"
        )

    @tts_group.command(name="join", description="Join VC and start Twitch read-aloud.")
    async def tts_join(self, interaction: discord.Interaction) -> None:
        """VC に入り、連携済みなら Twitch 読み上げを始める。"""
        if not interaction.user.voice or not interaction.user.voice.channel:
            await interaction.response.send_message(
                "❌ ボイスチャンネルに接続してから実行してください。",
                ephemeral=True,
            )
            return
        channel = interaction.user.voice.channel
        await interaction.response.defer(thinking=True)
        error = await self._connect_voice(interaction.guild, channel)
        if error:
            await interaction.followup.send(error, ephemeral=True)
            return
        linked = await self._add_twitch_listener(
            interaction.guild.id, interaction.user.id
        )
        self._auto_join_paused.setdefault(interaction.guild.id, set()).discard(
            interaction.user.id
        )
        self._auto_join_wakeup.set()
        detail = (
            " Twitchコメント読み上げも開始します。"
            if linked
            else " Twitch未連携のため、先に `/tts_setting` で連携してください。"
        )
        await interaction.followup.send(
            f"🔊 {channel.mention} に接続しました。" + detail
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
    ) -> None:
        """Discord ユーザーと Twitch チャンネルを連携する。"""
        try:
            target_id = int(user_id.strip().strip("<@!>"))
            if target_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            await interaction.response.send_message(
                "❌ DiscordユーザーIDは数値で入力してください。", ephemeral=True
            )
            return
        if (
            target_id != interaction.user.id
            and not interaction.user.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                "他のユーザーの連携を設定するにはサーバー管理権限が必要です。",
                ephemeral=True,
            )
            return
        try:
            channels = parse_twitch_channels(twitch)
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return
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
            logger.exception("Failed to save Twitch account link")
            await interaction.followup.send(f"❌ DB保存に失敗しました: {exc}")
            return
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

    @tts_group.command(
        name="autojoin",
        description="Show or change auto-join when your Twitch stream starts.",
    )
    @app_commands.describe(
        enabled="true to enable; false to disable. Leave empty to show the current setting."
    )
    async def tts_autojoin(
        self,
        interaction: discord.Interaction,
        enabled: Optional[bool] = None,
    ) -> None:
        """配信開始時の VC 自動参加を表示または変更する。"""
        if enabled is None:
            state = "ON" if self.auto_join_on_stream else "OFF"
            await interaction.response.send_message(
                f"配信開始時のVC自動参加は **{state}** です。", ephemeral=True
            )
            return
        if not interaction.user.guild_permissions.manage_guild:
            await interaction.response.send_message(
                "自動参加設定の変更はサーバー管理者のみ行えます。", ephemeral=True
            )
            return
        try:
            await self._save_tts_autojoin(enabled)
        except Exception as exc:
            logger.exception("Failed to save Twitch auto-join setting")
            await interaction.response.send_message(
                f"❌ DB保存に失敗しました: {exc}", ephemeral=True
            )
            return
        self.auto_join_on_stream = enabled
        self._auto_join_wakeup.set()
        state = "ON" if enabled else "OFF"
        await interaction.response.send_message(
            f"配信開始時のVC自動参加を **{state}** にしました（Bot全体）。"
        )

    @tts_group.command(
        name="stop", description="Stop one linked Twitch read-aloud in this server."
    )
    @app_commands.describe(user="Whose Twitch read-aloud to stop; defaults to you.")
    async def tts_stop(
        self,
        interaction: discord.Interaction,
        user: Optional[discord.Member] = None,
    ) -> None:
        """1 人分の Twitch 読み上げを止める。"""
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内で実行してください。", ephemeral=True
            )
            return
        target = user or interaction.user
        if (
            target.id != interaction.user.id
            and not interaction.user.guild_permissions.manage_guild
        ):
            await interaction.response.send_message(
                "他の人の読み上げを止める権限がありません。", ephemeral=True
            )
            return
        removed = await self._remove_twitch_listener(guild.id, target.id)
        if not removed:
            await interaction.response.send_message(
                "その人のTwitchコメントは読み上げていません。", ephemeral=True
            )
            return
        self._auto_join_paused.setdefault(guild.id, set()).add(target.id)
        speaker = self._twitch_speakers.get(guild.id)
        if speaker is None and guild.voice_client:
            await guild.voice_client.disconnect()
        await interaction.response.send_message(
            f"⏹ {target.mention} のTwitch読み上げを停止しました。"
        )

    @tts_group.command(
        name="leave",
        description="Stop all Twitch read-alouds and leave the voice channel.",
    )
    async def tts_leave(self, interaction: discord.Interaction) -> None:
        """ギルドの Twitch 読み上げを止めて VC を出る。"""
        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "サーバー内で実行してください。", ephemeral=True
            )
            return
        speaker = self._twitch_speakers.get(guild.id)
        if speaker is not None:
            self._auto_join_paused.setdefault(guild.id, set()).update(speaker.listeners)
        removed, _ = await self._remove_twitch_guild(guild.id)
        if guild.voice_client:
            await guild.voice_client.disconnect()
        await interaction.response.send_message(
            "👋 Twitch読み上げを停止してVCから退出しました。"
            if removed
            else "👋 VCから退出しました。"
        )

    @tts_group.command(
        name="status", description="Show Twitch read-aloud status in this server."
    )
    async def tts_status(self, interaction: discord.Interaction) -> None:
        """読み上げセッションの状態を返す。"""
        guild = interaction.guild
        speaker = self._twitch_speakers.get(guild.id) if guild else None
        if speaker is None:
            await interaction.response.send_message(
                "Twitch読み上げは停止中です。", ephemeral=True
            )
            return
        lines = [
            (
                "VC: "
                f"{guild.voice_client.channel.mention if guild.voice_client else '未接続'}"
            ),
            f"待機中: {speaker.queue_size}件",
        ]
        for user_id, channels in speaker.listeners.items():
            lines.append(
                f"・<@{user_id}> " + ", ".join(f"`#{c}`" for c in channels)
            )
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @tts_group.command(
        name="skip",
        description="Stop current Twitch TTS and discard its queued messages.",
    )
    async def tts_skip(self, interaction: discord.Interaction) -> None:
        """再生中の読み上げを止め、待機キューを捨てる。"""
        guild = interaction.guild
        speaker = self._twitch_speakers.get(guild.id) if guild else None
        if speaker is None:
            await interaction.response.send_message(
                "Twitch読み上げは停止中です。", ephemeral=True
            )
            return
        discarded = speaker.clear()
        voice = guild.voice_client if guild else None
        if voice and voice.is_playing() and isinstance(
            voice.source, (TTSAudioSource, discord.PCMVolumeTransformer)
        ):
            voice.stop()
        await interaction.response.send_message(
            f"⏭ 読み上げをスキップしました（待機 {discarded} 件破棄）。"
        )

    def _get_tts_lock(self, guild_id: int) -> asyncio.Lock:
        return self.tts_locks.setdefault(guild_id, asyncio.Lock())

    def _load_twitch_users(self) -> None:
        """Discord-user-to-Twitch links without overwriting a broken store."""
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
                    values = (
                        raw_channels if isinstance(raw_channels, list) else [raw_channels]
                    )
                    channels = tuple(
                        dict.fromkeys(
                            str(value).strip().lower().lstrip("#")
                            for value in values
                            if isinstance(value, str)
                            and TWITCH_LOGIN.fullmatch(
                                str(value).strip().lower().lstrip("#")
                            )
                        )
                    )
                except (TypeError, ValueError):
                    continue
                if channels:
                    loaded[user_id] = channels
            self.twitch_user_channels = loaded
            self._twitch_users_loaded_ok = True
        except Exception:
            logger.exception("Could not load Twitch account links")

    def _load_tts_autojoin(self) -> bool:
        try:
            data = self.settings_db.load(NS_TTS_AUTOJOIN_CONFIG)
            if data is None:
                return True
            if isinstance(data, dict) and isinstance(data.get("enabled"), bool):
                return data["enabled"]
        except Exception:
            logger.exception("Could not load Twitch TTS auto-join setting")
        return True

    async def _save_twitch_users(self) -> None:
        if not self._twitch_users_loaded_ok:
            raise RuntimeError(
                "Twitch account links could not be loaded; refusing to overwrite them"
            )
        data = {
            str(user_id): list(channels)
            for user_id, channels in self.twitch_user_channels.items()
        }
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
                return self._active_voice_client(guild) if guild is not None else None

            speaker = TwitchGuildSpeaker(
                guild_id,
                get_voice_client,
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

    async def _remove_twitch_guild(
        self, guild_id: int
    ) -> tuple[int, Optional[TwitchGuildSpeaker]]:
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
        # 他 Bot が辞書を更新している可能性があるので都度読み直す
        self._load_dictionary()
        self._load_speech_settings()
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
                guild,
                text,
                channel_settings["model_id"],
                channel_settings["style"],
                channel_settings["style_weight"],
                channel_settings["speed"],
                guild_settings.get("volume", self.default_volume),
                on_completed=on_cleanup,
            )
            if started:
                try:
                    await asyncio.wait_for(finished, timeout=120)
                except asyncio.TimeoutError:
                    logger.warning(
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
                logger.exception("Twitch auto-join check failed")
            try:
                await self._refresh_twitch_routes()
            except Exception:
                logger.exception("Twitch IRC watchdog failed")
            try:
                await asyncio.wait_for(self._auto_join_wakeup.wait(), timeout=15)
            except asyncio.TimeoutError:
                pass

    async def _auto_join_tick(self) -> None:
        if not self.auto_join_on_stream:
            self._live_channels = None
            return
        logins = sorted(
            {
                channel
                for channels in self.twitch_user_channels.values()
                for channel in channels
            }
        )
        if not logins:
            self._live_channels = None
            return
        try:
            live = await self._live_checker.live_logins(logins)
        except TwitchLiveError as exc:
            logger.warning("Could not query Twitch live status: %s", exc)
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
        in_voice = {
            user_id
            for channel in guild.voice_channels
            for user_id in channel.voice_states
        }
        for user_id in tuple(paused):
            channels = registered.get(user_id, ())
            if user_id not in in_voice or not any(
                channel in live for channel in channels
            ):
                paused.discard(user_id)

        groups: list[tuple[discord.VoiceChannel, tuple[int, ...]]] = []
        for channel in guild.voice_channels:
            members = tuple(
                user_id
                for user_id in channel.voice_states
                if user_id in registered and user_id not in paused
            )
            if members and any(
                twitch in live
                for user_id in members
                for twitch in registered[user_id]
            ):
                groups.append((channel, members))
        vc = self._active_voice_client(guild)
        if vc is not None:
            groups = [
                group
                for group in groups
                if vc.channel and group[0].id == vc.channel.id
            ]
        elif groups:
            fresh = [
                group
                for group in groups
                if any(
                    twitch in newly_live
                    for user_id in group[1]
                    for twitch in registered[user_id]
                )
            ]
            groups = sorted(
                fresh or groups, key=lambda group: (-len(group[1]), group[0].id)
            )
        if not groups:
            return
        channel, member_ids = groups[0]
        speaker = self._twitch_speakers.get(guild.id)
        candidates = tuple(
            user_id
            for user_id in member_ids
            if speaker is None or user_id not in speaker.listeners
        )
        if not candidates:
            return
        if vc is None:
            error = await self._connect_voice(guild, channel)
            if error:
                logger.warning("Twitch auto-join skipped: %s", error)
                return
        speaker = self._speaker_for_guild(guild.id)
        names: list[str] = []
        for user_id in candidates:
            speaker.add_listener(user_id, registered[user_id])
            member = guild.get_member(user_id)
            name = member.display_name if member else registered[user_id][0]
            name = re.sub(r"<a?:[^:]{1,32}:\d+>", "", name)
            name = re.sub(
                "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]",
                "",
                name,
            )
            name = (
                re.sub(r"\s+", " ", name).strip().removesuffix("さん")
                or registered[user_id][0]
            )
            names.append(name[:40])
        speaker.enqueue_announcement(
            "と".join(f"{name}さん" for name in names)
            + "のツイッチコメント読み上げを開始しました"
        )
        await self._refresh_twitch_routes()

    def _load_dictionary(self) -> None:
        self._dictionary_loaded_ok = False
        try:
            dictionary_data = self.settings_db.load(NS_SPEECH_DICTIONARY)
            if dictionary_data is None:
                self.speech_dictionary = {}
                self._dictionary_loaded_ok = True
                return
            if self._is_guild_scoped_dictionary(dictionary_data):
                self.speech_dictionary = dictionary_data
                self._dictionary_loaded_ok = True
            else:
                self.speech_dictionary = {}
        except Exception as exc:
            logger.error("[TwitchTTSCog] 辞書読み込みエラー: %s", exc)
            self.speech_dictionary = {}

    def _save_dictionary(self, guild_id: Optional[int] = None) -> None:
        if not self._dictionary_loaded_ok:
            return
        try:
            if guild_id is not None:
                guild_data = self.speech_dictionary.get(str(guild_id), {})
                self.settings_db.save_guild(NS_SPEECH_DICTIONARY, guild_id, guild_data)
            else:
                self.settings_db.save(NS_SPEECH_DICTIONARY, self.speech_dictionary)
        except Exception as exc:
            logger.error("[TwitchTTSCog] 辞書保存エラー: %s", exc)

    @staticmethod
    def _is_guild_scoped_dictionary(dictionary_data: Any) -> bool:
        if not isinstance(dictionary_data, dict):
            return False
        return all(
            str(guild_id).isdigit()
            and isinstance(entries, dict)
            and all(
                isinstance(word, str) and isinstance(reading, str)
                for word, reading in entries.items()
            )
            for guild_id, entries in dictionary_data.items()
        )

    def _get_guild_dictionary(
        self, guild_id: int, *, create: bool = False
    ) -> Dict[str, str]:
        guild_id_key = str(guild_id)
        if create:
            return self.speech_dictionary.setdefault(guild_id_key, {})
        existing = self.speech_dictionary.get(guild_id_key)
        if isinstance(existing, dict):
            return existing
        return {}

    async def _get_interaction_dictionary(
        self,
        interaction: discord.Interaction,
        *,
        create: bool = False,
    ) -> Optional[Dict[str, str]]:
        if interaction.guild is None:
            await interaction.response.send_message(
                "❌ 読み上げ辞書コマンドはサーバー内でのみ使用できます。",
                ephemeral=True,
            )
            return None
        return self._get_guild_dictionary(interaction.guild.id, create=create)

    def _apply_dictionary(self, guild_id: int, text: str) -> str:
        guild_dictionary = self._get_guild_dictionary(guild_id)
        if not guild_dictionary:
            return text
        cache_key = str(guild_id)
        cached = self._dictionary_patterns.get(cache_key)
        if cached is None:
            sorted_words = sorted(
                (word for word in guild_dictionary.keys() if word),
                key=len,
                reverse=True,
            )
            if not sorted_words:
                return text
            cached = re.compile("|".join(re.escape(word) for word in sorted_words))
            self._dictionary_patterns[cache_key] = cached
        return cached.sub(lambda match: guild_dictionary[match.group(0)], text)

    dictionary_group = app_commands.Group(
        name="dictionary", description="Manage the read-aloud dictionary."
    )

    @dictionary_group.command(
        name="add", description="Add a word to the read-aloud dictionary."
    )
    @app_commands.describe(word="Word to register.", reading="How to read it.")
    async def add_dictionary(
        self, interaction: discord.Interaction, word: str, reading: str
    ) -> None:
        dictionary = await self._get_interaction_dictionary(interaction, create=True)
        if dictionary is None:
            return
        if not word or not word.strip():
            await interaction.response.send_message(
                "❌ 単語は空文字や空白のみにはできません。",
                ephemeral=True,
            )
            return
        is_update = word in dictionary
        if (not is_update) and len(dictionary) >= 1000:
            await interaction.response.send_message(
                "❌ 辞書は 1000 件までです。",
                ephemeral=True,
            )
            return
        if len(word) > 64 or len(reading) > 64:
            await interaction.response.send_message(
                "❌ 単語と読みは 64 文字までです。",
                ephemeral=True,
            )
            return
        old_reading = dictionary.get(word)
        dictionary[word] = reading
        self._dictionary_patterns.pop(str(interaction.guild.id), None)
        self._save_dictionary(interaction.guild.id)
        embed = discord.Embed(
            title=f"📖 辞書を{'更新' if is_update else '追加'}しました",
            color=discord.Color.blue() if is_update else discord.Color.green(),
        )
        embed.add_field(name="単語", value=f"`{word}`", inline=False)
        if is_update:
            embed.add_field(name="変更前", value=f"`{old_reading}`", inline=True)
        embed.add_field(name="読み方", value=f"`{reading}`", inline=True)
        await interaction.response.send_message(embed=embed)

    @dictionary_group.command(
        name="remove", description="Remove a word from the read-aloud dictionary."
    )
    @app_commands.describe(word="Word to remove.")
    async def remove_dictionary(
        self, interaction: discord.Interaction, word: str
    ) -> None:
        dictionary = await self._get_interaction_dictionary(interaction, create=True)
        if dictionary is None:
            return
        if word not in dictionary:
            await interaction.response.send_message(
                f"❌ `{word}` は辞書にありません。", ephemeral=True
            )
            return
        reading = dictionary.pop(word)
        self._dictionary_patterns.pop(str(interaction.guild.id), None)
        self._save_dictionary(interaction.guild.id)
        embed = discord.Embed(title="📖 辞書から削除しました", color=discord.Color.orange())
        embed.add_field(name="単語", value=f"`{word}`", inline=True).add_field(
            name="読み方", value=f"`{reading}`", inline=True
        )
        await interaction.response.send_message(embed=embed)

    @staticmethod
    def _format_dictionary_embed_description(
        entries: List[tuple[str, str]], max_chars: int = 3900
    ) -> str:
        lines: List[str] = []
        total_len = 0
        omitted = 0
        for idx, (word, reading) in enumerate(entries):
            line = f"`{word}` → `{reading}`"
            added_len = len(line) + (1 if lines else 0)
            if total_len + added_len > max_chars:
                omitted = len(entries) - idx
                break
            lines.append(line)
            total_len += added_len
        if omitted > 0:
            lines.append(
                f"...ほか {omitted} 件（`/dictionary search` で絞り込んでください）"
            )
        return "\n".join(lines)

    @dictionary_group.command(name="list", description="List registered dictionary entries.")
    async def list_dictionary(self, interaction: discord.Interaction) -> None:
        dictionary = await self._get_interaction_dictionary(interaction)
        if dictionary is None:
            return
        if not dictionary:
            await interaction.response.send_message("📖 辞書は空です。", ephemeral=True)
            return
        description = self._format_dictionary_embed_description(
            sorted(dictionary.items())
        )
        embed = discord.Embed(
            title="📖 読み上げ辞書", description=description, color=discord.Color.blue()
        )
        await interaction.response.send_message(embed=embed)

    @dictionary_group.command(
        name="search", description="Search the dictionary for a word."
    )
    @app_commands.describe(query="Word to search (partial match).")
    async def search_dictionary(
        self, interaction: discord.Interaction, query: str
    ) -> None:
        dictionary = await self._get_interaction_dictionary(interaction)
        if dictionary is None:
            return
        results = {
            word: reading
            for word, reading in dictionary.items()
            if query.lower() in word.lower()
        }
        if not results:
            await interaction.response.send_message(
                f"❌ `{query}` に一致する単語は見つかりませんでした。",
                ephemeral=True,
            )
            return
        description = self._format_dictionary_embed_description(
            sorted(results.items())[:25]
        )
        embed = discord.Embed(
            title=f"🔍 検索結果: {query}",
            description=description,
            color=discord.Color.blue(),
        )
        await interaction.response.send_message(embed=embed)

    async def _handle_say_logic(
        self,
        guild: discord.Guild,
        text: str,
        model_id: int,
        style: str,
        style_weight: float,
        speed: float,
        volume: float,
        interaction: Optional[discord.Interaction] = None,
        on_completed: Optional[Callable[[], None]] = None,
    ) -> bool:
        """合成して VoiceClient から直接再生する。"""
        voice_client = self._active_voice_client(guild)
        if not voice_client or not voice_client.is_connected():
            if interaction:
                await interaction.followup.send(
                    "❌ Botがボイスチャンネルに接続していません。",
                    ephemeral=True,
                )
            return False
        processed_text = re.sub(r"https?://[\S]+", " URL省略 ", text)
        converted_text = self._apply_dictionary(guild.id, processed_text)
        if len(converted_text) > 200:
            converted_text = converted_text[:200] + " 以下省略"
        return await self._play_tts_directly(
            guild,
            converted_text,
            model_id,
            style,
            style_weight,
            speed,
            volume,
            interaction,
            on_completed,
        )

    async def _api_call_to_audio_data(
        self,
        text: str,
        model_id: int,
        style: str,
        style_weight: float,
        speed: float,
    ) -> Optional[bytes]:
        try:
            return await self.tts_worker.synthesize(
                text=text,
                style=style,
                style_weight=style_weight,
                speed=speed,
                noise_scale=self.config.get("noise_scale", 0.667),
                noise_w=self.config.get("noise_w", 0.8),
                length_scale=self.config.get("length_scale", 1.0),
            )
        except Exception as exc:
            logger.error("[TwitchTTSCog] 内製TTS処理エラー: %s", exc)
        if not self.api_url:
            return None
        endpoint = f"{self.api_url}/voice"
        params = {
            "text": text,
            "model_id": model_id,
            "style": style,
            "style_weight": style_weight,
            "speed": speed,
            "encoding": "wav",
        }
        try:
            timeout = aiohttp.ClientTimeout(total=30)
            async with self.session.post(
                endpoint, params=params, timeout=timeout
            ) as response:
                if response.status == 200:
                    return await response.read()
                return None
        except Exception as exc:
            logger.error("[TwitchTTSCog] 音声生成APIリクエストエラー: %s", exc)
            return None

    async def _play_tts_directly(
        self,
        guild: discord.Guild,
        text: str,
        model_id: int,
        style: str,
        style_weight: float,
        speed: float,
        volume: float,
        interaction: Optional[discord.Interaction] = None,
        on_completed: Optional[Callable[[], None]] = None,
    ) -> bool:
        voice_client = self._active_voice_client(guild)
        if not voice_client or not voice_client.is_connected():
            if interaction:
                await interaction.followup.send(
                    "❌ Botがボイスチャンネルに接続していません。",
                    ephemeral=True,
                )
            return False
        if voice_client.is_playing():
            if interaction:
                await interaction.followup.send(
                    "❌ 別の音声が再生中のため読み上げできませんでした。",
                    ephemeral=True,
                )
            return False
        wav_data = await self._api_call_to_audio_data(
            text, model_id, style, style_weight, speed
        )
        if not wav_data:
            if interaction:
                await interaction.followup.send(
                    "❌ 音声生成に失敗しました。", ephemeral=True
                )
            return False
        played = self._play_tts_audio_data(
            guild, text, wav_data, volume, on_completed
        )
        if not played and interaction:
            await interaction.followup.send(
                "❌ 音声の再生に失敗しました。", ephemeral=True
            )
        return played

    def _play_tts_audio_data(
        self,
        guild: discord.Guild,
        text: str,
        wav_data: bytes,
        volume: float,
        on_completed: Optional[Callable[[], None]] = None,
    ) -> bool:
        voice_client = self._active_voice_client(guild)
        if (
            not voice_client
            or not voice_client.is_connected()
            or voice_client.is_playing()
            or voice_client.is_paused()
        ):
            return False
        volume_source = None
        try:
            audio_buffer = io.BytesIO(wav_data)
            source = TTSAudioSource(
                audio_buffer,
                text=text,
                guild_id=guild.id,
                on_cleanup=on_completed,
                pipe=True,
            )
            volume_source = discord.PCMVolumeTransformer(source, volume=volume)

            def after_playback(error):
                if error:
                    logger.warning("[TwitchTTSCog] 再生エラー: %s", error)
                gc.collect()

            voice_client.play(volume_source, after=after_playback)
            del wav_data
            return True
        except discord.errors.ClientException as exc:
            logger.warning("[TwitchTTSCog] 再生エラー: %s", exc)
            try:
                if volume_source:
                    volume_source.cleanup()
            except Exception:
                pass
            return False
        except Exception as exc:
            logger.error("[TwitchTTSCog] TTS再生中の予期しないエラー: %s", exc)
            try:
                if volume_source:
                    volume_source.cleanup()
            except Exception:
                pass
            return False


async def setup(bot: commands.Bot) -> None:
    """tts.enabled が false ならロードしない。"""
    if "tts" not in bot.config:
        logger.warning(
            "'tts' section not found in configs/tts_config.yaml (merged config). "
            "TwitchTTSCog will not be loaded."
        )
        return
    tts_config = bot.config.get("tts", {})
    if not tts_config.get("enabled", True):
        logger.info(
            "TwitchTTSCog is disabled in configs/tts_config.yaml (tts.enabled=false)."
        )
        return
    await bot.add_cog(TwitchTTSCog(bot))
