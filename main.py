import asyncio
import json
import logging
import os
import sys
from typing import Optional

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from MOMOKA.GUI import attach_gui_logging, run_log_viewer_thread, set_bot_ref, set_dark_mode
from MOMOKA.storage import NS_LOGGING_CHANNELS, get_default_settings_db
from MOMOKA.utilities.command_i18n import CommandDescriptionTranslator
from MOMOKA.utilities.health_check import (
    attach_health_state,
    notify_health_startup,
    start_health_servers,
    stop_health_servers,
)
from MOMOKA.utilities.memory_monitor import register_bot, start_memory_monitor
from MOMOKA.utilities.restart_notice import shutdown_allowed_user_id
from MOMOKA.version import VERSION, get_build_date, status_version_string

# Python 3.11 未満では依存パッケージ（discord.py 2.7 / torch 等）の動作保証外のため起動を拒否する
if sys.version_info < (3, 11):
    # 現在のインタプリタバージョンをユーザー向けに表示する
    _current = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    # 標準エラーへ要件を明示して終了する
    sys.stderr.write(
        f"MOMOKA requires Python 3.11 or higher (detected {_current}).\n"
        "Please recreate the virtual environment with Python 3.11 "
        "(e.g. `py -3.11 -m venv .venv` or startMOMOKA.bat).\n"
    )
    # 非ゼロ終了コードでプロセスを終了する
    sys.exit(1)


def _preload_torch() -> None:
    """venv の torch を最優先で読み込み、C10 二重登録を防ぐ。

    PATH 上に別環境の ``torch\\lib``（例: グローバル Python 3.11 の torch 2.7）が
    残っていると、c10.dll が二重ロードされ
    ``Key already registered with the same priority: C10`` で即終了することがある。
    Discord ログイン直後の Cog（TTS / 画像）読込より前に確定させる。
    """
    # 現在の PATH を分割する
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    # 他環境の torch\\lib を除外した PATH を組み立てる
    filtered_parts = []
    for part in path_parts:
        # パス比較用に区切りを正規化する
        norm = part.replace("/", "\\").lower()
        # site-packages\\torch\\lib を含むエントリは衝突源なので捨てる
        if "\\torch\\lib" in norm:
            continue
        # 残すパスを追加する
        filtered_parts.append(part)
    # 浄化した PATH を書き戻す
    os.environ["PATH"] = os.pathsep.join(filtered_parts)
    try:
        # TTS / diffusers より先に torch 本体をロードする
        import torch  # noqa: F401
    except ImportError:
        # 画像・TTS 無効構成でも起動できるよう欠落は無視する
        return


# Cog 読込より前に torch を確定する（C10 衝突回避）
_preload_torch()


def _silence_win_proactor_connection_reset() -> None:
    """Windows Proactor の切断時 WinError 10054 traceback を抑止する。

    リモートが先に RST したあとの ``_call_connection_lost`` 内 shutdown が
    ConnectionResetError を投げ、asyncio が ERROR で連発する既知ノイズ。
    """
    # Windows 以外は何もしない
    if sys.platform != "win32":
        return
    try:
        # Proactor パイプ実装を取る
        from asyncio.proactor_events import _ProactorBasePipeTransport
    except ImportError:
        # 実装が無い環境はスキップ
        return
    # 元のコールバックを保持する
    _orig = _ProactorBasePipeTransport._call_connection_lost

    def _safe_call_connection_lost(self, exc) -> None:  # type: ignore[no-untyped-def]
        """shutdown 時の ConnectionResetError を握りつぶす。"""
        try:
            # 通常の切断処理
            _orig(self, exc)
        except ConnectionResetError:
            # WinError 10054: 既に切断済み
            return
        except OSError as err:
            # winerror が 10054 のときだけ無視する
            if getattr(err, "winerror", None) == 10054:
                return
            # それ以外は再送出
            raise

    # モンキーパッチを適用する
    _ProactorBasePipeTransport._call_connection_lost = _safe_call_connection_lost


# Windows asyncio 切断ノイズを抑える
_silence_win_proactor_connection_reset()

# Windows ダークモード（ログビューア用）を有効化する
set_dark_mode()

# --- ロギング設定の初期化 ---
# ルートロガーの設定
root_logger = logging.getLogger()
root_logger.setLevel(logging.INFO)

# 特定のロガーのログレベル設定
logging.getLogger("discord").setLevel(logging.WARNING)
logging.getLogger("openai").setLevel(logging.WARNING)
logging.getLogger("google.generativeai").setLevel(logging.WARNING)
logging.getLogger("google.ai").setLevel(logging.WARNING)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("asyncio").setLevel(logging.WARNING)
logging.getLogger("PIL").setLevel(logging.WARNING)


class _VoiceWsTimeoutLogFilter(logging.Filter):
    """discord.voice_state の WS TimeoutError 再接続ログを1行 WARN に圧縮する。"""

    def filter(self, record: logging.LogRecord) -> bool:
        # 対象メッセージ以外はそのまま通す
        if "Disconnected from voice" not in record.msg:
            return True
        # 再接続待ちログ以外はそのまま通す
        if "Reconnecting" not in record.msg:
            return True
        # 例外種別を取り出す（無い場合は対象外）
        exc = record.exc_info[1] if record.exc_info else None
        # TimeoutError 以外（ConnectionClosed 等）は ERROR+traceback のまま残す
        if not isinstance(exc, TimeoutError):
            return True
        # ERROR を WARNING へ落とす
        record.levelno = logging.WARNING
        # レベル名も合わせて書き換え
        record.levelname = "WARNING"
        # traceback を出さない
        record.exc_info = None
        # 整形済み traceback キャッシュも消す
        record.exc_text = None
        # 1行メッセージに差し替える（args の retry 秒を再利用）
        record.msg = "Voice WS timeout; reconnecting in %.2fs."
        return True


# VC 制御 WS の一時切断 traceback を抑制する
logging.getLogger("discord.voice_state").addFilter(_VoiceWsTimeoutLogFilter())

# GUI ログキューへルートロガー / stdout を接続する
# 注意: DiscordLogHandler は setup_hook 内で追加されるため、GUI と Discord の両方にログが送信される
log_queue, queue_handler, stdout_capture = attach_gui_logging(root_logger)

from MOMOKA.services.discord_handler import DiscordLogHandler, DiscordLogFormatter

class Momoka(commands.Bot):
    """MOMOKA Botのメインクラス"""

    def __init__(
        self,
        *args,
        config: dict,
        bot_id: str,
        bot_role: str,
        persona_key: str,
        display_name: str,
        cogs_to_load: list,
        enable_discord_logging: bool = True,
        **kwargs
    ):
        super().__init__(*args, **kwargs)
        # マージ済み設定辞書を保持する
        self.config = config
        # ボット識別子（例: "plana", "arona"）
        self.bot_id = bot_id
        # ボット役割（"primary" / "companion" / "tts"）
        self.bot_role = bot_role
        # ペルソナキー（例: "plana", "arona"）
        self.persona_key = persona_key
        # 表示名（例: "[PLANA]", "[ARONA]", "[MALKUTH]"）
        self.display_name = display_name
        # Discord ログ出力を有効化するか（primary のみ True）
        self.enable_discord_logging = enable_discord_logging
        # ステータスローテーション用テンプレートリスト
        self.status_templates = []
        # ステータスローテーション用インデックス
        self.status_index = 0
        # ロードする Cog のリスト（primary / companion で異なる）
        self.cogs_to_load = cogs_to_load
        # ランタイム設定用 SQLite（プロセス共通インスタンス）
        self.settings_db = get_default_settings_db()
        # ヘルスチェック用の Gateway / 初期化状態
        attach_health_state(self)
        # HTTP ヘルスチェックサーバ（run_bots で起動）
        self.health_server = None

    def is_admin(self, user_id: int) -> bool:
        """ユーザーが管理者かどうかをチェック"""
        # 設定値が文字列でも Discord の整数 ID と比較できるよう正規化する
        admin_ids = {
            int(admin_id)
            for admin_id in self.config.get('admin_user_ids', [])
            if str(admin_id).isdigit()
        }
        return user_id in admin_ids

    def is_channel_allowed_for_bot(
        self,
        channel_id: Optional[int],
        *,
        is_dm: bool = False,
    ) -> bool:
        """allowed_channel_ids 設定に基づき応答可否を返す。"""
        # 遅延 import（起動時循環回避）
        from MOMOKA.utilities.channel_allowlist import is_channel_allowed

        # DM 方針（未設定時は許可）
        allow_dm = bool(self.config.get("allowed_channel_allow_dm", True))
        # 共通判定
        return is_channel_allowed(
            channel_id,
            self.config.get("allowed_channel_ids", []),
            allow_dm=allow_dm,
            is_dm=is_dm,
        )

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        """スラッシュ／コンポーネント操作前の共通チャンネル制限。"""
        # DM 判定
        is_dm = interaction.guild is None
        # チャンネル ID
        channel_id = interaction.channel_id
        # 許可チェック
        if not self.is_channel_allowed_for_bot(channel_id, is_dm=is_dm):
            # 拒否時は ephemeral で通知を試みる
            try:
                # 未応答なら
                if not interaction.response.is_done():
                    # エラー返信
                    await interaction.response.send_message(
                        "This channel is not allowed. / このチャンネルでは応答しません。",
                        ephemeral=True,
                    )
            except Exception:
                # 通知失敗は握りつぶす
                pass
            # 実行拒否
            return False
        # 許可
        return True

    async def notify_active_users_of_restart(self) -> None:
        """利用中ユーザー（音楽・LLM など）へ再起動通知を送る。"""
        # Cog モジュールを import すると1つの読込失敗で全通知が止まるため、ロード済み Cog だけを見る
        tasks = [
            cog.notify_admin_restart()
            for cog in list(self.cogs.values())
            if callable(getattr(cog, "notify_admin_restart", None))
        ]
        # 対象が無ければ何もしない
        if not tasks:
            # 早期リターン
            return
        # 各 Cog の通知を並行実行し、例外は個別に収集する
        results = await asyncio.gather(*tasks, return_exceptions=True)
        # 失敗した通知だけログに残す
        for result in results:
            # 例外オブジェクトかどうかを判定する
            if isinstance(result, Exception):
                # 通知失敗を警告ログへ出す
                logging.warning("Failed to notify active users of restart: %s", result)

    async def close(self) -> None:
        """終了前に VC 状態を保存し、利用中ユーザーへ通知してから接続を閉じる。"""
        # シャットダウン開始をコンソール / GUI に出す
        logging.info("%s shutdown: starting graceful close", self.display_name)
        try:
            # 音楽 Cog があれば再起動用に VC セッションを先に保存する
            from MOMOKA.music.music_cog import MusicCog
            # Cog を名前で取得する
            music_cog = self.get_cog(MusicCog.COG_NAME)
            # persist メソッドがある場合のみ保存する
            if music_cog is not None and hasattr(
                music_cog, "persist_vc_sessions_for_restart"
            ):
                # 保存工程をログに残す
                logging.info(
                    "%s shutdown: persisting VC playback sessions",
                    self.display_name,
                )
                # notify より前にスナップショットを取る（notify は current_track を消す）
                await music_cog.persist_vc_sessions_for_restart()
        except Exception as e:
            # 保存失敗でもシャットダウン自体は継続する
            logging.warning(
                "%s persist_vc_sessions_for_restart failed during close: %s",
                self.display_name,
                e,
            )
        try:
            # 通知工程をログに残す
            logging.info(
                "%s shutdown: notifying active users of restart",
                self.display_name,
            )
            # Ctrl+C /shutdown 共通で再起動通知を送る
            await self.notify_active_users_of_restart()
        except Exception as e:
            # 通知失敗でもシャットダウン自体は継続する
            logging.warning(
                "%s notify_active_users_of_restart failed during close: %s",
                self.display_name,
                e
            )
        # Discord ログ Handler を先に外して Session is closed を防ぐ
        try:
            # ルートロガーのハンドラ一覧を走査する
            root = logging.getLogger()
            # DiscordLogHandler だけ取り外す
            for handler in list(root.handlers):
                # クラス名で判定する（循環 import 回避）
                if handler.__class__.__name__ == "DiscordLogHandler":
                    # ハンドラを閉じる
                    try:
                        handler.close()
                    except Exception:
                        pass
                    # ルートから除去する
                    root.removeHandler(handler)
        except Exception as e:
            # ハンドラ除去失敗はシャットダウンを止めない
            logging.debug("%s DiscordLogHandler detach failed: %s", self.display_name, e)
        # Discord Gateway 切断へ進むことをログする
        logging.info(
            "%s shutdown: closing Discord connection",
            self.display_name,
        )
        # 終了開始時点でヘルスを異常扱いにする
        health_state = getattr(self, "health_state", None)
        if health_state is not None:
            health_state.mark_closed()
        # discord.py 本来のクローズ処理へ進む
        await super().close()
        # この Bot の HTTP ヘルスチェックを止める（他 Bot には影響しない）
        health_server = getattr(self, "health_server", None)
        if health_server is not None:
            try:
                await health_server.stop()
            except Exception as e:
                logging.warning(
                    "%s health check server stop failed during close: %s",
                    self.display_name,
                    e,
                )
            self.health_server = None
        # 切断完了をログする
        logging.info("%s shutdown: Discord connection closed", self.display_name)

    async def setup_hook(self):
        """Botの初期セットアップ（ログイン後、接続準備完了前）"""
        # 実行中の Python バージョンを起動ログへ残す（3.11 前提の切り分け用）
        logging.info(
            "%s Runtime Python %s.%s.%s (MOMOKA requires 3.11.x)",
            self.display_name,
            sys.version_info.major,
            sys.version_info.minor,
            sys.version_info.micro,
        )

        # self.config は __init__ で渡されているため、ファイル読み込みは不要
        logging.info("%s マージ済み設定を使用して起動します。", self.display_name)

        # プレゼンス文言は YAML（presence.status_rotation）のみ。コード内ハードコードは使わない
        presence_cfg = self.config.get("presence") or {}
        # presence.status_rotation を優先する
        status_templates = presence_cfg.get("status_rotation")
        # 無ければ旧トップレベル status_rotation（互換）
        if not isinstance(status_templates, list) or not status_templates:
            status_templates = self.config.get("status_rotation")
        # リスト以外・空はローテ無し（activity_type=none 以外なら文言なしのまま）
        if not isinstance(status_templates, list):
            status_templates = []
        # 文字列要素だけ残す
        status_templates = [
            str(item) for item in status_templates if str(item).strip()
        ]
        # 未設定なら案内ログを出す
        if not status_templates:
            logging.info(
                "%s presence.status_rotation が空です。"
                "表示文言は configs/core_config.yaml の presence.status_rotation で設定してください。",
                self.display_name,
            )
        # テンプレートを保持する
        self.status_templates = status_templates
        # ステータスローテーションタスクを開始する
        self.rotate_status.start()
        # メモリ計測対象として登録する
        register_bot(self)
        # primary だけ定期計測を開始する（二重起動は内部で無視）
        if self.bot_id == "plana":
            # 設定が無ければ既定 5 分
            monitor_cfg = {}
            # bot.config から取る
            raw_monitor = (self.config or {}).get("memory_monitor")
            # dict なら使う
            if isinstance(raw_monitor, dict):
                monitor_cfg = raw_monitor
            # 定期ログを開始する
            start_memory_monitor(monitor_cfg)

        # Discord ログ出力は primary のみ有効化する
        if self.enable_discord_logging:
            # 設定辞書からログチャンネル ID リストを取得する
            log_channel_ids_from_config = self.config.get('log_channel_ids', [])
            # リスト形式でなければ空リストに戻す
            if not isinstance(log_channel_ids_from_config, list):
                log_channel_ids_from_config = []
                logging.warning(
                    "%s configs/core_config.yaml の 'log_channel_ids' はリスト形式である必要があります。",
                    self.display_name
                )

            # SQLite から追加のチャンネル ID を読み込む
            log_channel_ids_from_db = []
            try:
                # settings DB から logging_channels namespace を取る
                data = self.settings_db.load(NS_LOGGING_CHANNELS)
                # リスト形式かつ全要素が int であれば採用する
                if isinstance(data, list) and all(isinstance(i, int) for i in data):
                    log_channel_ids_from_db = data
                elif data is None:
                    # 未移行時は空で起動する（移行スクリプト実行を前提）
                    logging.info(
                        "%s logging_channels が DB に無いため空リストで起動します。",
                        self.display_name,
                    )
            except Exception as e:
                logging.error(
                    "%s logging_channels の読込中にエラーが発生しました: %s",
                    self.display_name,
                    e,
                )

            # 設定ファイルと DB のチャンネル ID を統合する
            all_log_channel_ids = list(set(log_channel_ids_from_config + log_channel_ids_from_db))

            # チャンネル ID が設定されていれば Discord ログハンドラを追加する
            if all_log_channel_ids:
                try:
                    # Discord ログハンドラを作成する
                    discord_handler = DiscordLogHandler(
                        bot=self,
                        channel_ids=all_log_channel_ids,
                        interval=6.0,
                    )
                    # ログレベルを INFO に設定する
                    discord_handler.setLevel(logging.INFO)
                    # フォーマッタを設定する
                    discord_formatter = DiscordLogFormatter('%(asctime)s - %(levelname)s - [%(funcName)s] %(message)s')
                    discord_handler.setFormatter(discord_formatter)
                    # ルートロガーへハンドラを追加する
                    root_logger.addHandler(discord_handler)
                    logging.info(
                        "%s Discord へのロギングをチャンネル ID %s で有効化しました。",
                        self.display_name,
                        all_log_channel_ids
                    )
                except Exception as e:
                    logging.error("%s DiscordLogHandler の初期化中にエラーが発生しました: %s", self.display_name, e)
            else:
                logging.warning("%s ログ送信先の Discord チャンネルが設定されていません。", self.display_name)

        # Cog のロードを開始する
        logging.info("%s Cog のロードを開始します...", self.display_name)
        loaded_cogs_count = 0
        # Cog リストを順番にロードする
        for module_path in self.cogs_to_load:
            try:
                # Cog をロードする
                await self.load_extension(module_path)
                logging.info("%s   > Cog '%s' のロードに成功しました。", self.display_name, module_path)
                # ロード成功数を加算する
                loaded_cogs_count += 1
            except commands.ExtensionAlreadyLoaded:
                logging.debug("%s Cog '%s' は既にロードされています。", self.display_name, module_path)
            except commands.ExtensionNotFound:
                logging.error(
                    "%s   > Cog '%s' が見つかりません。ファイルパスを確認してください。",
                    self.display_name,
                    module_path
                )
            except commands.NoEntryPointError:
                logging.error(
                    "%s   > Cog '%s' に setup 関数が見つかりません。Cog として正しく実装されていますか？",
                    self.display_name,
                    module_path
                )
            except Exception as e:
                logging.error(
                    "%s   > Cog '%s' のロード中に予期しないエラーが発生しました: %s",
                    self.display_name,
                    module_path,
                    e,
                    exc_info=True
                )
        logging.info(
            "%s Cog のロードが完了しました。合計 %d 個の Cog をロードしました。",
            self.display_name,
            loaded_cogs_count
        )

        # primary 以外は同期タイミングをずらす（rate limit 回避）
        if self.bot_role == "companion":
            # ARONA は primary の 2 秒後
            await asyncio.sleep(2)
        elif self.bot_role != "primary":
            # MALKUTH など第3体はさらに遅らせる
            await asyncio.sleep(4)

        # description 多言語 Translator を sync 前に登録する（name は英語固定）
        try:
            # YAML カタログベースの Translator をセットする
            await self.tree.set_translator(
                CommandDescriptionTranslator(
                    self.config,
                    bot_role=self.bot_role,
                )
            )
            # 登録成功をログに残す
            logging.info("%s コマンド description Translator を登録しました。", self.display_name)
        except Exception as e:
            # Translator 失敗でも起動は継続する（英語デフォルトのみ）
            logging.error(
                "%s コマンド description Translator の登録に失敗しました: %s",
                self.display_name,
                e,
                exc_info=True,
            )

        # スラッシュコマンドの同期を行う
        if self.config.get('sync_slash_commands', True):
            try:
                # テストギルド ID が設定されているか確認する
                test_guild_id = self.config.get('test_guild_id')
                if test_guild_id:
                    # テストギルドへグローバルコマンドを複製して同期する
                    guild_obj = discord.Object(id=int(test_guild_id))
                    self.tree.copy_global_to(guild=guild_obj)
                    synced_commands = await self.tree.sync(guild=guild_obj)
                    logging.info(
                        "%s %d 個のスラッシュコマンドをテストギルド %s に同期しました。",
                        self.display_name,
                        len(synced_commands),
                        test_guild_id
                    )
                else:
                    # グローバルに同期する
                    synced_commands = await self.tree.sync()
                    logging.info(
                        "%s %d 個のグローバルスラッシュコマンドを同期しました。",
                        self.display_name,
                        len(synced_commands)
                    )
            except Exception as e:
                logging.error(
                    "%s スラッシュコマンドの同期中にエラーが発生しました: %s",
                    self.display_name,
                    e,
                    exc_info=True
                )
        else:
            logging.info("%s スラッシュコマンドの同期は設定で無効化されています。", self.display_name)

        # エラーハンドラを設定する
        self.tree.on_error = self.on_app_command_error

        # setup_hook 完了をヘルス判定へ渡す（READY 前なので HTTP はまだ 503）
        health_state = getattr(self, "health_state", None)
        if health_state is not None:
            health_state.mark_initialized()

    async def on_connect(self) -> None:
        """Gateway ソケット接続。再接続完了まではヘルスを上げない。"""
        # 状態オブジェクトを取る
        health_state = getattr(self, "health_state", None)
        # 無ければ何もしない
        if health_state is None:
            return
        # 再接続中ログ
        health_state.mark_gateway_connecting()

    async def on_disconnect(self) -> None:
        """Gateway 切断。再接続中はヘルスを 503 にする。"""
        # 状態オブジェクトを取る
        health_state = getattr(self, "health_state", None)
        # 無ければ何もしない
        if health_state is None:
            return
        # 切断を記録する
        health_state.mark_gateway_disconnected()

    async def on_resumed(self) -> None:
        """Gateway RESUME 成功。ヘルスを復帰可能にする。"""
        # 状態オブジェクトを取る
        health_state = getattr(self, "health_state", None)
        # 無ければ何もしない
        if health_state is None:
            return
        # 再接続成功
        health_state.mark_gateway_resumed()

    async def on_ready(self) -> None:
        """READY 受信。初回接続または IDENTIFY 再接続の完了。"""
        # 状態オブジェクトを取る
        health_state = getattr(self, "health_state", None)
        # 無ければ何もしない
        if health_state is None:
            return
        # READY を記録する
        health_state.mark_gateway_ready()
        # 初回 READY で監視 URL をログ / Discord ログチャンネルへ出す
        notify_health_startup(self)

    def _resolve_discord_status(self, raw: object) -> discord.Status:
        """core_config.presence.status 文字列を discord.Status に変換する。"""
        # 未設定はオンライン扱い
        key = str(raw or "online").strip().lower()
        # エイリアスを正規名へ寄せる
        if key in ("do_not_disturb", "do-not-disturb", "busy"):
            key = "dnd"
        if key in ("offline",):
            key = "invisible"
        # 許容値マップ
        mapping = {
            "online": discord.Status.online,
            "idle": discord.Status.idle,
            "dnd": discord.Status.dnd,
            "invisible": discord.Status.invisible,
        }
        # 不明値は警告して online にフォールバック
        if key not in mapping:
            logging.warning(
                "%s Unknown presence.status=%r; falling back to online",
                self.display_name,
                raw,
            )
            return discord.Status.online
        return mapping[key]

    def _build_presence_activity(
        self,
        status_text: str,
        presence_config: dict,
    ):
        """core_config.presence.activity_type に応じた Activity を組み立てる。"""
        # 種別文字列を正規化する
        activity_type = str(
            presence_config.get("activity_type") or "streaming"
        ).strip().lower()
        # アクティビティ無し
        if activity_type in ("none", "off", "clear"):
            return None
        # streaming 用 URL（未設定時は既定 Twitch）
        streaming_url = presence_config.get(
            "streaming_url",
            "https://www.twitch.tv/coffinnoob299",
        )
        # 空 URL でも Streaming は作れるが Discord が弾くことがあるため補完する
        if not streaming_url:
            streaming_url = "https://www.twitch.tv/coffinnoob299"
        # 種別に応じて Activity を返す
        if activity_type == "streaming":
            return discord.Streaming(name=status_text, url=str(streaming_url))
        if activity_type == "listening":
            return discord.Activity(
                type=discord.ActivityType.listening,
                name=status_text,
            )
        if activity_type == "watching":
            return discord.Activity(
                type=discord.ActivityType.watching,
                name=status_text,
            )
        if activity_type == "competing":
            return discord.Activity(
                type=discord.ActivityType.competing,
                name=status_text,
            )
        if activity_type == "playing":
            return discord.Game(name=status_text)
        # 未知の種別は警告して従来どおり streaming に倒す
        logging.warning(
            "%s Unknown presence.activity_type=%r; falling back to streaming",
            self.display_name,
            activity_type,
        )
        return discord.Streaming(name=status_text, url=str(streaming_url))

    @tasks.loop(seconds=15)
    async def rotate_status(self):
        """ボットのプレゼンス（状態・アクティビティ）を定期的に更新する。"""
        # プレゼンス設定を読む
        presence_config = self.config.get("presence") or {}
        if not isinstance(presence_config, dict):
            presence_config = {}
        # オンライン状態を解決する
        discord_status = self._resolve_discord_status(
            presence_config.get("status")
        )
        # アクティビティ種別（none なら文言ローテ不要）
        activity_type = str(
            presence_config.get("activity_type") or "streaming"
        ).strip().lower()
        # 文言テンプレートが無く、かつ none 以外なら更新しない
        if not self.status_templates and activity_type not in ("none", "off", "clear"):
            return
        # 表示文言を決める（none のときは空でよい）
        status_text = ""
        if self.status_templates and activity_type not in ("none", "off", "clear"):
            # 次のテンプレートを選ぶ
            status_template = self.status_templates[self.status_index]
            # インデックスを進める
            self.status_index = (self.status_index + 1) % len(self.status_templates)
            # プレースホルダを置換する
            try:
                status_text = status_template.format(
                    guild_count=len(self.guilds),
                    # セマンティックバージョン（例: 1.0.0）
                    version=VERSION,
                    # 最終 git コミット日 YYYY-MM-DD
                    build_date=get_build_date(),
                    # 旧既定と同じ「prjMOMOKA Ver.YYYY-MM-DD」全文
                    status_version=status_version_string(),
                )
            except (KeyError, ValueError, IndexError):
                # プレースホルダ不正時はそのまま使う
                status_text = str(status_template)
        # Activity を組み立てる
        activity = self._build_presence_activity(status_text, presence_config)
        # Discord へ反映する
        try:
            await self.change_presence(status=discord_status, activity=activity)
        except (aiohttp.client_exceptions.ClientConnectionResetError, ConnectionResetError) as e:
            logging.warning("Failed to rotate status due to connection reset: %s", e)
        except Exception as e:
            logging.error("Failed to rotate status: %s", e)

    @rotate_status.before_loop
    async def before_rotate_status(self):
        """ステータスローテーションタスクの開始を待機"""
        await self.wait_until_ready()

    async def on_command_error(self, ctx: commands.Context, error: commands.CommandError):
        """通常コマンド（プレフィックスコマンド）のエラーハンドリング"""
        # CommandNotFoundエラーは無視（コマンドを探すモードを無効化）
        if isinstance(error, commands.CommandNotFound):
            return  # エラーを無視して何もしない
        
        # その他のエラーはログに記録（必要に応じて処理）
        logging.debug(f"コマンドエラー: {error}")

    async def _send_app_command_error(
        self,
        interaction: discord.Interaction,
        message: str,
    ) -> None:
        """スラッシュコマンドのエラー応答を重複なく送信する。"""
        # 応答期限切れの場合はDiscordがinteraction tokenを破棄している。
        if interaction.is_expired():
            logging.debug("Skipping app-command error response: interaction expired")
            return
        try:
            # 初回応答済みなら followup を使い、二重応答エラーを防ぐ。
            if interaction.response.is_done():
                await interaction.followup.send(message, ephemeral=True)
            else:
                await interaction.response.send_message(message, ephemeral=True)
        except discord.NotFound:
            # 送信直前に期限切れになったケースでは、二次エラーにしない。
            logging.debug("Skipping app-command error response: interaction not found")

    async def on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ):
        """スラッシュコマンドのエラーハンドリング"""
        # InvokeError は元例外を取り出して適切なエラー種別で判定する
        original_error = (
            error.original
            if isinstance(error, app_commands.CommandInvokeError)
            else error
        )

        if isinstance(original_error, app_commands.MissingPermissions):
            await self._send_app_command_error(
                interaction,
                "❌ このコマンドを実行する権限がありません。",
            )
        elif isinstance(
            original_error,
            (app_commands.BotMissingPermissions, discord.Forbidden),
        ):
            await self._send_app_command_error(
                interaction,
                "❌ ボットに必要な権限がありません。管理者に連絡してください。",
            )
        elif isinstance(original_error, app_commands.CommandOnCooldown):
            await self._send_app_command_error(
                interaction,
                "⏳ このコマンドは "
                f"{original_error.retry_after:.1f} 秒後に再試行できます。",
            )
        elif isinstance(original_error, app_commands.CheckFailure):
            return
        else:
            # 未分類の例外は原因を記録し、利用者には共通メッセージだけを返す
            logging.error("コマンドエラー: %s", original_error, exc_info=original_error)
            await self._send_app_command_error(
                interaction,
                "❌ コマンドの実行中にエラーが発生しました。",
            )


# CONFIG_FILE / DEFAULT_CONFIG_FILE は削除済み — configs/*.yaml を使用

# ===============================================================
# ===== Cog ロードリスト ========================================
# ===============================================================
# プライマリボット（PLANA）が読み込む全 Cog
PRIMARY_COGS = [
    'MOMOKA.count.count_cog',
    'MOMOKA.images.image_commands_cog',
    'MOMOKA.llm.llm_cog',
    'MOMOKA.link_fix.link_fix_cog',
    'MOMOKA.media_downloader.ytdlp_downloader_cog',
    'MOMOKA.music.music_cog',
    'MOMOKA.notifications.earthquake_notification_cog',
    'MOMOKA.notifications.twitch_notification_cog',
    'MOMOKA.party.party_cog',
    'MOMOKA.tracker.r6s_tracker_cog',
    'MOMOKA.tracker.valorant_tracker_cog',
    'MOMOKA.tts.tts_cog',
    'MOMOKA.utilities.guild_events_cog',
    'MOMOKA.utilities.slash_command_cog',
    'MOMOKA.utilities.latex_command_cog',
]

# コンパニオンボット（ARONA）が読み込む軽量 Cog（LLM / 音楽 / スラッシュコマンド）
COMPANION_COGS = [
    'MOMOKA.llm.llm_cog',
    'MOMOKA.music.music_cog',
    'MOMOKA.utilities.guild_events_cog',
    'MOMOKA.utilities.slash_command_cog',
    'MOMOKA.utilities.latex_command_cog',
]

# Twitch 読み上げ専用ボット（MALKUTH）が読み込む Cog
TTS_COGS = [
    'MOMOKA.tts.twitch_tts_cog',
    'MOMOKA.utilities.guild_events_cog',
    'MOMOKA.utilities.slash_command_cog',
]

# ===============================================================

if __name__ == "__main__":
    momoka_art = r"""
███╗   ███╗ ██████╗ ███╗   ███╗ ██████╗ ██╗  ██╗ █████╗ 
████╗ ████║██╔═══██╗████╗ ████║██╔═══██╗██║ ██╔╝██╔══██╗
██╔████╔██║██║   ██║██╔████╔██║██║   ██║█████╔╝ ███████║
██║╚██╔╝██║██║   ██║██║╚██╔╝██║██║   ██║██╔═██╗ ██╔══██║
██║ ╚═╝ ██║╚██████╔╝██║ ╚═╝ ██║╚██████╔╝██║  ██╗██║  ██║
╚═╝     ╚═╝ ╚═════╝ ╚═╝     ╚═╝ ╚═════╝ ╚═╝  ╚═╝╚═╝  ╚═╝
    """
    print(momoka_art)
    
    # ログビューアをスレッドで起動する
    log_viewer_thread = run_log_viewer_thread(log_queue)
    # 成否は runner 側が詳細ログを出す（ここは起動要求のみ）
    print("ホスト GUI の起動を要求しました（詳細は直後のログ）。")

    # --- 設定の読み込みとバリデーション ---
    from MOMOKA.config.loader import (
        get_bot_entry,
        load_merged_config,
        validate_bot_tokens,
    )
    from MOMOKA.bots.registry import registry
    from MOMOKA.llm.concurrency import init_concurrency
    from MOMOKA.services.bgutil_provider import (
        BgutilProviderConfig,
        BgutilProviderManager,
    )
    from MOMOKA.media_downloader.tunnel_file_server import (
        MediaShareConfig,
        TunnelFileServer,
    )
    from MOMOKA.storage import resolve_settings_db

    # configs/*.yaml を統合した設定辞書を読み込む
    try:
        # マージ済み設定辞書を取得する
        merged_config = load_merged_config()
        print("INFO: configs/bots_config.yaml などの設定を統合しました。")
    except Exception as e_load:
        print(f"CRITICAL: 設定ファイルの読み込み中にエラーが発生しました: {e_load}")
        sys.exit(1)

    # ボットトークンの存在確認を行う
    try:
        # PLANA / ARONA / MALKUTH のトークンをバリデーションする
        validate_bot_tokens(merged_config)
        print("INFO: ボットトークンのバリデーションに成功しました。")
    except ValueError as e_token:
        print(f"CRITICAL: {e_token}")
        sys.exit(1)

    # マージ済み設定から共有PO Token Provider設定を構築する。
    bgutil_config = BgutilProviderConfig.from_mapping(merged_config)
    # PLANA/ARONAで共有するProvider Managerを一度だけ生成する。
    bgutil_manager = BgutilProviderManager(bgutil_config)
    # /download_* 用の localhost 一時配信（Cloudflare Tunnel 公開・DB 再起動耐性）
    media_share_config = MediaShareConfig.from_mapping(merged_config)
    media_share_server = TunnelFileServer(
        media_share_config,
        settings_db=resolve_settings_db(),
    )

    # 通常チャット / 討論の並列背圧を初期化する
    try:
        # Chat と Debate で枠を分離する
        init_concurrency(merged_config)
        print("INFO: LLM 並列背圧（concurrency）を初期化しました。")
    except Exception as e_conc:
        print(f"CRITICAL: concurrency 初期化中にエラーが発生しました: {e_conc}")
        sys.exit(1)

    # --- Discord Intents / AllowedMentions の設定 ---
    # 全ボット共通の Intents を作成する
    intents = discord.Intents.default()
    intents.guilds = True
    intents.guild_messages = True
    intents.dm_messages = True
    intents.voice_states = True
    # Message Content Intent（特権）を明示ON — Developer Portal側も各Botで有効必須
    intents.message_content = True
    intents.members = False
    intents.presences = False

    # メンション設定を作成する
    allowed_mentions = discord.AllowedMentions(everyone=False, users=True, roles=False, replied_user=True)
    # Bot ごとのメッセージキャッシュ件数（既定 1000）。編集・削除イベントは使っていないため小さくする
    message_cache_size = 100

    # --- PLANA（プライマリボット）の作成 ---
    # PLANA の設定ブロックを取得する
    plana_bot_config = merged_config['bots']['plana']
    # PLANA のトークンを取得する
    plana_token = plana_bot_config['token']
    # PLANA のペルソナキーを取得する
    plana_persona = plana_bot_config.get('persona', 'plana')
    # PLANA の表示名を取得する
    plana_display = plana_bot_config.get('display_name', 'PLANA')

    def _command_prefix(bot, message):
        """設定されたテキスト接頭辞のみ返す（空ならプレフィックス無効）。"""
        # 収集先
        prefixes = []
        # 音楽用
        music_prefix = str(merged_config.get("music_cog_prefix") or "").strip()
        # LLM 用
        llm_prefix = str(merged_config.get("llm_cog_prefix") or "").strip()
        # 非空のみ採用
        if music_prefix:
            prefixes.append(music_prefix)
        # LLM が別値なら追加
        if llm_prefix and llm_prefix not in prefixes:
            prefixes.append(llm_prefix)
        # 空リスト = テキストプレフィックス無効（スラッシュのみ）
        return prefixes

    # PLANA ボットインスタンスを作成する
    plana_bot = Momoka(
        command_prefix=_command_prefix,
        intents=intents,
        help_command=None,
        allowed_mentions=allowed_mentions,
        max_messages=message_cache_size,
        config=merged_config,
        bot_id='plana',
        bot_role='primary',
        persona_key=plana_persona,
        display_name=plana_display,
        cogs_to_load=PRIMARY_COGS,
        enable_discord_logging=True,  # primary のみ Discord へログ出力
    )
    # レジストリへ PLANA を登録する
    registry.register('plana', plana_bot, plana_display)
    # 一時配信サーバを primary に渡す（cog が参照）
    plana_bot.media_share_server = media_share_server
    print(f"INFO: PLANA ボットを作成し、レジストリへ登録しました。")

    # --- ARONA（コンパニオンボット）の作成 ---
    # ARONA の設定ブロックを取得する
    arona_bot_config = merged_config['bots']['arona']
    # ARONA のトークンを取得する
    arona_token = arona_bot_config['token']
    # ARONA のペルソナキーを取得する
    arona_persona = arona_bot_config.get('persona', 'arona')
    # ARONA の表示名を取得する
    arona_display = arona_bot_config.get('display_name', 'ARONA')

    # ARONA ボットインスタンスを作成する
    arona_bot = Momoka(
        command_prefix=_command_prefix,
        intents=intents,
        help_command=None,
        allowed_mentions=allowed_mentions,
        max_messages=message_cache_size,
        config=merged_config,
        bot_id='arona',
        bot_role='companion',
        persona_key=arona_persona,
        display_name=arona_display,
        cogs_to_load=COMPANION_COGS,
        enable_discord_logging=False,  # companion は Discord ログ出力しない
    )
    # レジストリへ ARONA を登録する
    registry.register('arona', arona_bot, arona_display)
    print(f"INFO: ARONA ボットを作成し、レジストリへ登録しました。")

    # --- MALKUTH（Twitch 読み上げ専用ボット）の作成 ---
    # MALKUTH の設定ブロックを取得する（無ければ起動しない）
    try:
        malkuth_bot_config = get_bot_entry(merged_config, 'malkuth')
    except KeyError:
        print(
            "CRITICAL: configs/bots_config.yaml に bots.malkuth がありません。"
            " bots_config.default.yaml の malkuth ブロックを追加してください。"
        )
        sys.exit(1)
    # MALKUTH のトークンを取得する
    malkuth_token = malkuth_bot_config['token']
    # ペルソナは読み上げ専用のため LLM では使わないが識別子として保持する
    malkuth_persona = malkuth_bot_config.get('persona', 'malkuth')
    # 表示名
    malkuth_display = malkuth_bot_config.get('display_name', 'MALKUTH')

    # MALKUTH ボットインスタンスを作成する
    malkuth_bot = Momoka(
        command_prefix=_command_prefix,
        intents=intents,
        help_command=None,
        allowed_mentions=allowed_mentions,
        max_messages=message_cache_size,
        config=merged_config,
        bot_id='malkuth',
        bot_role='tts',
        persona_key=malkuth_persona,
        display_name=malkuth_display,
        cogs_to_load=TTS_COGS,
        enable_discord_logging=False,  # 読み上げ専用は Discord ログ出力しない
    )
    # レジストリへ MALKUTH を登録する
    registry.register('malkuth', malkuth_bot, malkuth_display)
    print(f"INFO: MALKUTH ボットを作成し、レジストリへ登録しました。")

    # GUI 稼働モニタ / シャットダウンボタンから参照できるように PLANA を共有する
    set_bot_ref(plana_bot)

    # ===============================================================
    # ===== シャットダウン / Cogリロードコマンド（PLANA のみ） =======
    # ===============================================================
    @plana_bot.tree.command(
        name="shutdown",
        description="Shut down all bots after notifying users (owner only).",
    )
    async def shutdown_command(interaction: discord.Interaction):
        # support.developer_user_id のみ許可する（未設定なら誰も不可）
        allowed_uid = shutdown_allowed_user_id(
            getattr(plana_bot, "config", None)
        )
        # 未設定または不一致なら拒否する
        if allowed_uid is None or interaction.user.id != allowed_uid:
            # 権限不足を ephemeral で返す
            await interaction.response.send_message(
                "❌ You are not allowed to use this command.",
                ephemeral=True,
            )
            # 処理終了
            return
        # シャットダウン開始を応答する
        await interaction.response.send_message(
            "Shutting down all bots... Active users will be notified.",
            ephemeral=False,
        )
        # 実行者をログに残す
        logging.info(
            "/shutdown was executed by user %s (%s)",
            interaction.user,
            interaction.user.id,
        )
        # レジストリの全ボットをクローズする（再起動通知を含む）
        await registry.close_all()

    @plana_bot.tree.command(name="list_plana_cogs", description="List loaded PLANA cogs.")
    async def list_plana_cogs(interaction: discord.Interaction):
        # ロード済み拡張機能のリストを取得する
        loaded_extensions = list(plana_bot.extensions.keys())
        if not loaded_extensions:
            await interaction.response.send_message("現在ロードされているCogはありません。", ephemeral=False)
            return

        # Cog リストを整形する
        cog_list = "\n".join([f"• `{ext}`" for ext in sorted(loaded_extensions)])
        await interaction.response.send_message(
            f"**PLANA ロード済みCog一覧** ({len(loaded_extensions)}個):\n{cog_list}",
            ephemeral=False
        )

    # --- 全ボットの起動 ---
    async def run_bots():
        """PLANA / ARONA / MALKUTH を並行起動する。"""
        try:
            try:
                # Discord接続前にPO Token Providerを準備する。
                provider_ready = await bgutil_manager.start()
            except Exception as e_provider:
                # 必須設定では不完全な音楽機能で起動しない。
                if bgutil_config.required:
                    # 元の起動失敗を外側へ伝える。
                    raise
                # 任意設定ならProvider無しの劣化運転を選ぶ。
                provider_ready = False
                # 劣化運転を明確に警告する。
                logging.warning(
                    "BgUtils Provider is unavailable; continuing without it: %s",
                    e_provider,
                )
            # yt-dlpラッパーへProvider接続先を共有する。
            from MOMOKA.music.plugins.ytdlp_wrapper import (
                set_bgutil_provider_base_url,
            )
            # Provider利用可能時だけplugin URLを有効化する。
            set_bgutil_provider_base_url(
                bgutil_manager.base_url if provider_ready else None
            )
            # Cloudflare Tunnel 向け localhost 配信を起動する
            try:
                media_share_ready = await media_share_server.start()
            except Exception as e_share:
                logging.error(
                    "media_share failed to start: %s", e_share, exc_info=True
                )
                media_share_ready = False
            if not media_share_ready:
                logging.warning(
                    "media_share is not ready; /download_* share links will fail "
                    "until external_services.media_share is configured."
                )
            # READY 前から /health を上げ、未接続中は 503 を返す
            await start_health_servers((plana_bot, arona_bot, malkuth_bot))
            # 全ボットを並行起動する
            await asyncio.gather(
                plana_bot.start(plana_token),
                arona_bot.start(arona_token),
                malkuth_bot.start(malkuth_token),
            )
        except Exception as e_run:
            # 実行中のエラーをログに残す
            logging.critical(f"ボットの実行中に致命的なエラーが発生しました: {e_run}", exc_info=True)
            print(f"CRITICAL: ボットの実行中に致命的なエラーが発生しました: {e_run}")
            # 外側の終了コード処理へ失敗を伝える。
            raise
        finally:
            # キャンセル・Ctrl+Cを含む全経路で全Botを閉じる。
            logging.info("Shutdown: closing all bots")
            await registry.close_all()
            # close 漏れがあってもヘルスチェック HTTP を止める
            leftover_health = []
            for bot in (plana_bot, arona_bot, malkuth_bot):
                server = getattr(bot, "health_server", None)
                if server is not None:
                    leftover_health.append(server)
            if leftover_health:
                logging.info("Shutdown: stopping health check servers")
                await stop_health_servers(leftover_health)
            # 一時配信を止める
            logging.info("Shutdown: stopping media_share")
            await media_share_server.stop()
            # Bot停止後に自分が所有するProviderだけを停止する。
            logging.info("Shutdown: stopping BgUtils provider")
            await bgutil_manager.stop()
            # 最終ログをコンソール / GUI / ファイルへ押し出す
            from MOMOKA.GUI.logging_bridge import flush_all_logging

            # ハンドラと stdout を flush する
            flush_all_logging()
            # GUI SSE に最終行が届く余裕を置く（その後ウィンドウを閉じる）
            logging.info("Shutdown: complete (closing Host GUI after log drain)")
            # 完了メッセージ自体も flush する
            flush_all_logging()
            # SSE 配信待ち（短い固定待ち）
            await asyncio.sleep(1.0)
            # ホスト Tauri GUI も落とす（コンソール pause 阻害防止）
            try:
                from MOMOKA.GUI.runner import stop_host_gui

                stop_host_gui()
            except Exception:
                pass

    # asyncio イベントループで全ボットを起動する
    try:
        asyncio.run(run_bots())
    except KeyboardInterrupt:
        # 既に run_bots 内で処理済み
        print("INFO: シャットダウン完了。")
    except Exception as e_main:
        logging.critical(f"メインループで致命的なエラーが発生しました: {e_main}", exc_info=True)
        print(f"CRITICAL: メインループで致命的なエラーが発生しました: {e_main}")
        sys.exit(1)
