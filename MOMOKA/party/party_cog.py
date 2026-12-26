""" `/party` のスラッシュコマンド。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict

import discord
from discord import app_commands
from discord.ext import commands

from MOMOKA.party.database import Database
from MOMOKA.party.service import (
    REASON_CREATOR,
    CreateStatus,
    DeleteStatus,
    ModifyStatus,
    attach_card_message,
    create_party,
    create_text,
    delete_created_party,
    delete_text,
    discard_party,
    guild_lock,
    list_parties,
    sweep_unlocked_guild_locks,
    modify_note,
    modify_text,
)
from MOMOKA.party.tasks import purge_if_due, start_sunday_task
from MOMOKA.party.views import (
    MENTIONS,
    JoinButton,
    LeaveButton,
    build_card,
    build_list_view,
    close_card,
    edit_card,
    database_from,
    place_board,
    refresh_board,
    remove_placed_board,
    reply_ephemeral,
)

logger = logging.getLogger(__name__)

# リポジトリルート（MOMOKA/party/party_cog.py → 3 つ上）。
_PROJECT_ROOT = Path(__file__).resolve().parents[2]

# 既定のパーティ DB パス（リポジトリ相対）。
_DEFAULT_DB_PATH = "data/party.db"


class PartyCog(commands.Cog):
    """4人パーティの作成、メモ編集、削除、一覧、掲示板。"""

    # スラッシュコマンドグループ。
    party = app_commands.Group(name="party", description="4人パーティの募集")

    def __init__(self, bot: commands.Bot) -> None:
        # Bot 参照を保持する。
        self.bot = bot
        # マージ済み設定から party セクションを取る。
        config: Dict[str, Any] = getattr(bot, "config", None) or {}
        # party キーが無ければ空 dict。
        section = config.get("party") or {}
        # dict 以外は無視する。
        if not isinstance(section, dict):
            section = {}
        # 相対パスはリポジトリルート基準で解決する。
        self._database_path = _resolve_database_path(
            section.get("database_path") or _DEFAULT_DB_PATH
        )

    async def cog_load(self) -> None:
        """DB を開き、永続ボタンと日曜タスクを登録する。"""
        # 専用 SQLite を開く。
        database = Database(self._database_path)
        # views / tasks が参照する属性へ載せる。
        setattr(self.bot, "party_db", database)
        # 再起動後の参加・退出は、メッセージ側の View が無くてもここへ来る。
        self.bot.add_dynamic_items(JoinButton, LeaveButton)
        # 日曜 0:00 JST の全削除ループを開始する。
        start_sunday_task(self.bot)
        # 未使用ギルドロックの定期掃除
        self._lock_sweep_task = asyncio.create_task(
            self._sweep_guild_locks_loop(), name="party-lock-sweep"
        )
        logger.info("パーティ DB を開きました: %s", self._database_path)

    async def _sweep_guild_locks_loop(self) -> None:
        """未ロックのギルド別ロックを定期削除する。"""
        # 停止まで繰り返す
        while True:
            try:
                # 1 時間ごと
                await asyncio.sleep(3600)
                # 未使用ロックを捨てる
                sweep_unlocked_guild_locks()
            except asyncio.CancelledError:
                # unload
                raise
            except Exception:
                # 掃除失敗でも続ける
                pass

    async def cog_unload(self) -> None:
        """日曜タスクを止め、動的ボタンと DB を外す。"""
        # bot に残したループ参照を取る。
        sunday_purge = getattr(self.bot, "sunday_purge", None)
        # 動いていればキャンセルする。
        if sunday_purge is not None and getattr(sunday_purge, "is_running", lambda: False)():
            sunday_purge.cancel()
        # ロック掃除タスクを止める
        lock_sweep = getattr(self, "_lock_sweep_task", None)
        if lock_sweep is not None:
            lock_sweep.cancel()
        # 永続ボタンを外す
        try:
            self.bot.remove_dynamic_items(JoinButton, LeaveButton)
        except Exception:
            pass
        # DB を閉じる
        database = getattr(self.bot, "party_db", None)
        if database is not None:
            try:
                close = getattr(database, "close", None)
                if callable(close):
                    close()
            except Exception:
                pass
            # bot 属性を消す
            try:
                delattr(self.bot, "party_db")
            except Exception:
                setattr(self.bot, "party_db", None)

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        """ログインのたびに、停止中へ過ぎた日曜を1回だけ確認する。"""
        # DB が未初期化なら何もしない。
        if getattr(self.bot, "party_db", None) is None:
            return
        # 取りこぼしがあれば削除する。
        await purge_if_due(self.bot)

    @party.command(name="create", description="パーティを作成する")
    @app_commands.describe(
        name="パーティ名（80文字以内）",
        note="メモ（任意、300文字以内）",
    )
    @app_commands.guild_only()
    async def create(
        self,
        interaction: discord.Interaction,
        name: str,
        note: str | None = None,
    ) -> None:
        """公開カードを出し、作成者をリーダーにする。応答は全員に見える。"""
        guild_id = interaction.guild_id
        channel_id = interaction.channel_id
        # DM では募集を作らない。guild_only でもここでもう一度見る。
        if guild_id is None or channel_id is None or interaction.user is None:
            await reply_ephemeral(interaction, "サーバーの中で実行してください。")
            return
        # パーティ DB を取る。
        database = database_from(self.bot)
        # ギルド単位で直列化する。
        async with guild_lock(guild_id):
            try:
                from MOMOKA.utilities.memory_monitor import record_event

                record_event("party_create")
            except Exception:
                pass
            # 募集を作成する。
            outcome = create_party(
                database,
                guild_id=guild_id,
                channel_id=channel_id,
                creator_id=interaction.user.id,
                name=name,
                note=note,
            )
            # バリデーション失敗と作成済みは、本人にだけ返す。
            if outcome.status is not CreateStatus.CREATED or outcome.party is None:
                await reply_ephemeral(interaction, create_text(outcome.status))
                return
            # 成功時の本体は、このチャンネルに残るカード。
            party = outcome.party
            try:
                await interaction.response.send_message(
                    view=build_card(party),
                    ephemeral=False,
                    allowed_mentions=MENTIONS,
                )
            except discord.HTTPException:
                # カードが無い募集を残すと、削除するまで再作成できない。
                discard_party(database, party.id)
                logger.exception("パーティカードを送信できませんでした: %s", party.id)
                # 未応答ならエラーを返す。
                if not interaction.response.is_done():
                    await reply_ephemeral(
                        interaction,
                        "パーティカードを送信できませんでした。",
                    )
                return
            try:
                # 送信済みメッセージを取る。
                message = await interaction.original_response()
                # 参加・退出のあと、このメッセージを編集する。
                attach_card_message(database, party.id, message.id)
            except discord.HTTPException:
                logger.exception("パーティカードを紐付けできませんでした: %s", party.id)
            # 掲示板があれば件数を増やす。
            await refresh_board(self.bot, guild_id)

    @party.command(name="modify", description="リーダーがメモを編集する")
    @app_commands.describe(note="新しいメモ。空にするとメモを消します（300文字以内）")
    @app_commands.guild_only()
    async def modify(self, interaction: discord.Interaction, note: str) -> None:
        """今のリーダーだけがメモを書き換える。返事は本人だけ。"""
        guild_id = interaction.guild_id
        # サーバー外は拒否する。
        if guild_id is None or interaction.user is None:
            await reply_ephemeral(interaction, "サーバーの中で実行してください。")
            return
        # ギルド単位で直列化する。
        async with guild_lock(guild_id):
            # メモを更新する。
            outcome = modify_note(
                database_from(self.bot),
                guild_id=guild_id,
                user_id=interaction.user.id,
                note=note,
            )
            # 成否は実行者だけに見せる。
            await reply_ephemeral(interaction, modify_text(outcome.status))
            # 更新できたときだけ、公開カードと掲示板のメモを描き直す。
            if outcome.status is not ModifyStatus.UPDATED or outcome.party is None:
                return
            await edit_card(self.bot, outcome.party)
            await refresh_board(self.bot, guild_id)

    @party.command(name="delete", description="自分が作成したパーティを削除する")
    @app_commands.guild_only()
    async def delete(self, interaction: discord.Interaction) -> None:
        """作成者だけが、引数なしで自分の募集を消す。返事は本人だけ。"""
        guild_id = interaction.guild_id
        # サーバー外は拒否する。
        if guild_id is None or interaction.user is None:
            await reply_ephemeral(interaction, "サーバーの中で実行してください。")
            return
        # ギルド単位で直列化する。
        async with guild_lock(guild_id):
            # 作成者の募集を消す。
            outcome = delete_created_party(
                database_from(self.bot),
                guild_id=guild_id,
                creator_id=interaction.user.id,
            )
            # 成否は実行者だけに見せる。
            await reply_ephemeral(interaction, delete_text(outcome.status))
            # 削除できたときだけ、公開カードと掲示板を閉じる。
            if outcome.status is not DeleteStatus.DELETED or outcome.party is None:
                return
            await close_card(self.bot, outcome.party, REASON_CREATOR)
            await refresh_board(self.bot, guild_id)

    @party.command(name="list", description="このサーバーのパーティ一覧を表示する")
    @app_commands.describe(ephemeral="自分だけに表示する（規定値: オン）")
    @app_commands.guild_only()
    async def party_list(
        self,
        interaction: discord.Interaction,
        ephemeral: bool = True,
    ) -> None:
        """このギルドの募集だけを Components V2 で出す。規定では本人だけ。"""
        guild_id = interaction.guild_id
        # サーバー外は拒否する。
        if guild_id is None:
            await reply_ephemeral(interaction, "サーバーの中で実行してください。")
            return
        # ギルド内の募集を読む。
        parties = list_parties(database_from(self.bot), guild_id)
        # false のときだけ、今いるチャンネルの全員に見える。
        await interaction.response.send_message(
            view=build_list_view(parties),
            ephemeral=ephemeral,
            allowed_mentions=MENTIONS,
        )

    @party.command(name="board", description="パーティ掲示板をこのチャンネルに設置する")
    @app_commands.guild_only()
    @app_commands.checks.bot_has_permissions(
        view_channel=True,
        send_messages=True,
        read_message_history=True,
    )
    async def board(self, interaction: discord.Interaction) -> None:
        """今のチャンネルへ掲示板を貼り、以後の募集更新で編集し続ける。"""
        guild_id = interaction.guild_id
        channel = interaction.channel
        # スレッドやテキストチャンネル以外には貼らない。
        if guild_id is None or not isinstance(channel, discord.abc.Messageable):
            await reply_ephemeral(interaction, "このチャンネルには掲示板を置けません。")
            return
        # 古い掲示板の削除と複数枚の送信が3秒を超えてもよいように、先に受ける。
        await interaction.response.defer(ephemeral=True)
        # ギルド単位で直列化する。
        async with guild_lock(guild_id):
            try:
                await place_board(self.bot, guild_id=guild_id, channel=channel)
            except discord.HTTPException:
                logger.exception("掲示板を投稿できませんでした: guild=%s", guild_id)
                await reply_ephemeral(
                    interaction,
                    "掲示板を投稿できませんでした。ボットの権限を確認してください。",
                )
                return
            # 設置完了を本人だけに返す。
            await reply_ephemeral(interaction, "掲示板をこのチャンネルに設置しました。")

    @party.command(name="board-delete", description="このサーバーのパーティ掲示板を削除する")
    @app_commands.guild_only()
    async def board_delete(self, interaction: discord.Interaction) -> None:
        """掲示板だけを消す。募集は残し、返事は実行した人だけに見せる。"""
        guild_id = interaction.guild_id
        # サーバー外は拒否する。
        if guild_id is None:
            await reply_ephemeral(interaction, "サーバーの中で実行してください。")
            return
        # 複数枚の削除が3秒を超えてもよいように、先に受ける。
        await interaction.response.defer(ephemeral=True)
        # ギルド単位で直列化する。
        async with guild_lock(guild_id):
            # 今いるサーバーの掲示板だけを対象にする。
            removed = await remove_placed_board(self.bot, guild_id)
            # 未設置なら本人にだけ知らせる。
            if not removed:
                await reply_ephemeral(interaction, "このサーバーに掲示板はありません。")
                return
            # 削除完了を本人だけに返す。
            await reply_ephemeral(interaction, "掲示板を削除しました。")

    async def cog_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        """チェック失敗と予期しない例外を、本人向けの短い文にする。"""
        # CheckFailure の内側を取り出す。
        original = getattr(error, "original", error)
        # サーバー外ではコマンド自体を進めない。
        if isinstance(original, app_commands.NoPrivateMessage):
            await reply_ephemeral(interaction, "サーバーの中で実行してください。")
            return
        # 掲示板に必要なチャンネル権限が足りない。
        if isinstance(original, app_commands.BotMissingPermissions):
            await reply_ephemeral(
                interaction,
                "ボットに、チャンネルの閲覧、メッセージ送信、メッセージ履歴の閲覧が必要です。",
            )
            return
        # 想定外はログに残す。
        logger.exception("パーティコマンドに失敗しました", exc_info=original)
        await reply_ephemeral(
            interaction,
            "処理に失敗しました。時間をおいてもう一度実行してください。",
        )


def _resolve_database_path(raw: str | Path) -> Path:
    """相対パスをリポジトリルート基準の絶対パスにする。"""
    # Path 化する。
    path = Path(raw)
    # 絶対ならそのまま使う。
    if path.is_absolute():
        return path
    # リポジトリルート相対で解決する。
    return (_PROJECT_ROOT / path).resolve()


async def setup(bot: commands.Bot) -> None:
    """Cog を読み込む。"""
    await bot.add_cog(PartyCog(bot))
