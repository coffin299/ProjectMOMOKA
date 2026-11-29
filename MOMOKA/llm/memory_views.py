# MOMOKA/llm/memory_views.py
# /memory list 用 Components V2（メモ一覧 + 行ごと削除）。
from __future__ import annotations

from typing import TYPE_CHECKING, List, Optional

import discord

from MOMOKA.utilities.locale import pick_str

if TYPE_CHECKING:
    from MOMOKA.llm.plugins.memory_manager import MemoryManager

# 1 画面に出すメモ上限（Section + ボタンの上限対策）
_MAX_VISIBLE = 15


class MemoryListLayoutView(discord.ui.LayoutView):
    """個人メモリ一覧。各行に削除ボタンを付ける。"""

    def __init__(
        self,
        *,
        memory_manager: "MemoryManager",
        owner_id: int,
        notes: List[str],
        lang: str = "en",
        timeout: Optional[float] = 300.0,
    ) -> None:
        # 操作タイムアウト
        super().__init__(timeout=timeout)
        # MemoryManager 参照
        self.memory_manager = memory_manager
        # 所有者（この人だけ削除可）
        self.owner_id = int(owner_id)
        # 表示中メモ（削除後に更新）
        self.notes = list(notes)
        # UI 言語
        self.lang = "ja" if lang == "ja" else "en"
        # 期限切れフラグ
        self._expired = False
        # 初回組み立て
        self._build()

    def _build(self) -> None:
        """見出しと各メモの Section（削除ボタン付き）を組み直す。"""
        # 既存子を消す
        self.clear_items()
        # コンテナ
        container = discord.ui.Container(accent_color=discord.Color.blurple())
        # 件数
        total = len(self.notes)
        # 見出し
        if total == 0:
            # 空のとき
            body = pick_str(
                self.lang,
                ja="### 📝 あなたのメモリ\n保存されたメモはありません。",
                en="### 📝 Your Memory\nNo notes saved yet.",
            )
            # 本文だけ載せる
            container.add_item(discord.ui.TextDisplay(body))
            # ルートへ
            self.add_item(container)
            # 終了
            return
        # 表示件数
        visible = self.notes[:_MAX_VISIBLE]
        # 切り詰め案内
        truncated = ""
        # 上限超過時
        if total > _MAX_VISIBLE:
            truncated = pick_str(
                self.lang,
                ja=f"\n（先頭 {_MAX_VISIBLE} / {total} 件を表示）",
                en=f"\n(Showing first {_MAX_VISIBLE} of {total})",
            )
        # 見出し本文
        header = pick_str(
            self.lang,
            ja=f"### 📝 あなたのメモリ（{total} 件）{truncated}\n削除ボタンで個別に消せます。",
            en=f"### 📝 Your Memory ({total}){truncated}\nUse Delete to remove a note.",
        )
        # 見出しを載せる
        container.add_item(discord.ui.TextDisplay(header))
        # 各メモ行
        for index, note in enumerate(visible):
            # 区切り
            container.add_item(discord.ui.Separator())
            # 表示用に短くする
            shown = " ".join(str(note).split())
            # 長すぎる場合は省略
            if len(shown) > 200:
                shown = shown[:197] + "..."
            # 行本文
            line = f"**{index + 1}.** {shown}"
            # 削除ボタン
            button = discord.ui.Button(
                label=pick_str(self.lang, ja="削除", en="Delete"),
                style=discord.ButtonStyle.danger,
                disabled=self._expired,
            )
            # コールバックを束縛する
            button.callback = self._bind_delete(index)
            # Section（本文 + accessory ボタン）
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(line),
                    accessory=button,
                )
            )
        # ルートへ
        self.add_item(container)

    def _bind_delete(self, index: int):
        """行番号を閉じ込めた削除コールバック。"""

        async def callback(interaction: discord.Interaction) -> None:
            # 削除処理へ渡す
            await self._delete_at(interaction, index)

        # コールバックを返す
        return callback

    async def _delete_at(self, interaction: discord.Interaction, index: int) -> None:
        """指定インデックスのメモを削除して再描画する。"""
        # 期限切れ
        if self._expired:
            # ephemeral で案内
            await interaction.response.send_message(
                pick_str(
                    self.lang,
                    ja="この一覧は期限切れです。`/memory list` を再実行してください。",
                    en="This list expired. Run `/memory list` again.",
                ),
                ephemeral=True,
            )
            # 終了
            return
        # 所有者以外は拒否
        if interaction.user.id != self.owner_id:
            # ephemeral で拒否
            await interaction.response.send_message(
                pick_str(
                    self.lang,
                    ja="自分のメモリだけ操作できます。",
                    en="Only the owner can manage this memory list.",
                ),
                ephemeral=True,
            )
            # 終了
            return
        # 削除を実行する
        removed = await self.memory_manager.delete_memory_at(self.owner_id, index)
        # 見つからなければ再読込して再描画
        if removed is None:
            # 最新を取り直す
            self.notes = self.memory_manager.list_memories(self.owner_id)
            # 組み直す
            self._build()
            # 編集する
            await interaction.response.edit_message(view=self)
            # 終了
            return
        # 最新一覧を取る
        self.notes = self.memory_manager.list_memories(self.owner_id)
        # 組み直す
        self._build()
        # メッセージを更新する
        await interaction.response.edit_message(view=self)

    async def on_timeout(self) -> None:
        """タイムアウト後はボタンを無効化する。"""
        # 期限切れにする
        self._expired = True
        # 組み直す
        self._build()
        # 紐づくメッセージを取る
        message = getattr(self, "message", None)
        # 無ければ何もしない
        if message is None:
            return
        try:
            # 無効化済み View で更新
            await message.edit(view=self)
        except (discord.HTTPException, discord.NotFound):
            # 編集失敗は無視する
            return
