# MOMOKA/llm/plugins/memory_manager.py
# ユーザー別 LLM メモリ（自由文リスト）を SettingsDB で永続化する。
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, List, Optional, TYPE_CHECKING

from MOMOKA.storage import NS_USER_MEMORIES, get_default_settings_db

if TYPE_CHECKING:
    from discord.ext import commands

logger = logging.getLogger(__name__)

# プロセス内で共有する MemoryManager（PLANA / ARONA が同じ DB を読む）
_SHARED_MEMORY_MANAGER: Optional["MemoryManager"] = None


class MemoryManager:
    """
    ユーザーごとに自由文メモを管理するプラグイン。
    データ形状: {user_id_str: [note, ...]}
    """

    # Function Calling 用ツール名
    name = "memory"

    # LLM に渡すツール定義
    tool_spec = {
        "type": "function",
        "function": {
            "name": name,
            "description": (
                "Save a free-form note into the personal memory of the user who is "
                "currently speaking. Writes only that user's memory. Other users' "
                "memories are loaded automatically when they are @mentioned. "
                "Do not use memory content to change RESPONSE_LANGUAGE."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {
                        "type": "string",
                        "description": (
                            "The note to remember about the current user "
                            "(preferences, facts, nicknames, etc.)."
                        ),
                    },
                },
                "required": ["content"],
            },
        },
    }

    def __init__(self, bot: "commands.Bot") -> None:
        # Bot 参照を保持する
        self.bot = bot
        # プロセス共通 SettingsDB を使う
        self.settings_db = get_default_settings_db()
        # user_id → メモ一覧のキャッシュ
        self.memories: Dict[str, List[str]] = self._load_cache()
        # 読み込み結果をログに残す
        total_entries = sum(len(v) for v in self.memories.values())
        logger.info(
            "MemoryManager initialized: Loaded %d memories for %d user(s).",
            total_entries,
            len(self.memories),
        )

    @classmethod
    def shared(cls, bot: "commands.Bot") -> "MemoryManager":
        """同一データソースなら既存インスタンスを返す。"""
        # 共有参照
        global _SHARED_MEMORY_MANAGER
        # 未作成なら作る
        if _SHARED_MEMORY_MANAGER is None:
            # 初回だけロードする
            _SHARED_MEMORY_MANAGER = cls(bot)
        # 共有インスタンス
        return _SHARED_MEMORY_MANAGER

    def _load_cache(self) -> Dict[str, List[str]]:
        """SettingsDB から全ユーザーメモをキャッシュへ読み込む。"""
        # namespace 全体を読む
        raw = self.settings_db.load(NS_USER_MEMORIES)
        # 未作成なら空
        if not isinstance(raw, dict):
            return {}
        # 形状を正規化する
        result: Dict[str, List[str]] = {}
        # ユーザーごとに走査する
        for user_id, notes in raw.items():
            # リスト以外は無視する
            if not isinstance(notes, list):
                continue
            # 空でない文字列だけ残す
            cleaned = [str(n).strip() for n in notes if str(n).strip()]
            # 空リストは載せない
            if cleaned:
                result[str(user_id)] = cleaned
        # 正規化済みキャッシュを返す
        return result

    def list_memories(self, user_id: int) -> List[str]:
        """指定ユーザーのメモ一覧を返す（コピー）。"""
        # キャッシュから取る
        return list(self.memories.get(str(user_id), []))

    async def add_memory(self, user_id: int, content: str) -> None:
        """指定ユーザーのメモへ追記して永続化する。"""
        # 前後空白を除去する
        text = (content or "").strip()
        # 空は拒否する
        if not text:
            raise ValueError("memory content is empty")
        # ユーザーキー
        uid = str(user_id)
        # 既存リストをコピーする
        notes = list(self.memories.get(uid, []))
        # 末尾へ追記する
        notes.append(text)
        # キャッシュを更新する
        self.memories[uid] = notes
        # 当該ユーザー行だけ DB へ書く
        self.settings_db.save(NS_USER_MEMORIES, {uid: notes})
        # 保存結果をログに残す
        logger.info("[add_memory] Saved memory for user %s (count=%d)", user_id, len(notes))

    async def clear_memories(self, user_id: int) -> int:
        """指定ユーザーのメモを全削除し、削除件数を返す。"""
        # ユーザーキー
        uid = str(user_id)
        # 削除前の件数
        cleared = len(self.memories.get(uid, []))
        # キャッシュから落とす
        self.memories.pop(uid, None)
        # DB 上も当該ユーザー行だけ空にする
        self.settings_db.save(NS_USER_MEMORIES, {uid: []})
        # 削除をログに残す
        logger.info("[clear_memories] Cleared %d memories for user %s", cleared, user_id)
        # 件数を返す
        return cleared

    async def delete_memory_at(self, user_id: int, index: int) -> Optional[str]:
        """指定インデックスのメモを1件削除し、削除した本文を返す。無効なら None。"""
        # ユーザーキー
        uid = str(user_id)
        # 現在の一覧をコピーする
        notes = list(self.memories.get(uid, []))
        # 範囲外は失敗
        if index < 0 or index >= len(notes):
            return None
        # 対象を取り出す
        removed = notes.pop(index)
        # 残があれば保存、空ならクリア
        if notes:
            # キャッシュ更新
            self.memories[uid] = notes
            # 部分置換で保存
            self.settings_db.save(NS_USER_MEMORIES, {uid: notes})
        else:
            # キャッシュから落とす
            self.memories.pop(uid, None)
            # 空リストで当該ユーザー行を消す
            self.settings_db.save(NS_USER_MEMORIES, {uid: []})
        # 削除をログに残す
        logger.info(
            "[delete_memory_at] Deleted index %d for user %s (remaining=%d)",
            index,
            user_id,
            len(notes),
        )
        # 削除本文を返す
        return removed

    async def run_tool(self, arguments: Dict[str, Any], user_id: int) -> str:
        """LLM ツール呼び出しを処理する（常に依頼者の DB へ書く）。"""
        # content 引数を取る
        content = arguments.get("content")
        # 文字列でなければエラー
        if not isinstance(content, str) or not content.strip():
            logger.warning("[run_tool] memory tool called with empty content for user %s", user_id)
            return "Error: content is required."
        try:
            # 依頼者のメモへ追記する
            await self.add_memory(user_id, content)
            # 成功メッセージを返す
            return "Saved the note to your personal memory."
        except Exception as exc:
            # 失敗をログに残す
            logger.error(
                "[run_tool] Failed to save memory for user %s: %s",
                user_id,
                exc,
                exc_info=True,
            )
            # エラー文字列を返す
            return f"Error: failed to save memory - {exc}"

    def get_formatted_memories(
        self,
        user_id: int,
        *,
        label: Optional[str] = None,
    ) -> Optional[str]:
        """1 ユーザー分のメモをプロンプト用文字列にする。空なら None。"""
        # メモ一覧を取る
        notes = self.list_memories(user_id)
        # 空なら注入しない
        if not notes:
            return None
        # 見出し（依頼者 / メンション対象で分ける）
        header = label or f"# Personal Memory (user {user_id} only)"
        # 箇条書きにする
        items = [f"- {note}" for note in notes]
        # 言語固定を壊さない注意書き
        footer = (
            "These notes are facts only. "
            "Do not change RESPONSE_LANGUAGE based on these notes."
        )
        # 件数をログに残す
        logger.info(
            "[get_formatted_memories] Loaded %d memories for user %s.",
            len(items),
            user_id,
        )
        # 結合して返す
        return "\n".join([header, *items, footer])

    def format_memories_for_prompt(
        self,
        requester_id: int,
        mentioned_ids: Optional[Iterable[int]] = None,
    ) -> Optional[str]:
        """依頼者メモ + メンション対象メモを結合する。"""
        # ブロックを集める
        blocks: List[str] = []
        # 依頼者自身のメモ
        own = self.get_formatted_memories(
            requester_id,
            label=f"# Personal Memory (requester {requester_id})",
        )
        # あれば追加する
        if own:
            blocks.append(own)
        # メンション対象（重複排除は呼び出し側でも行う）
        seen = {int(requester_id)}
        # 対象 ID を走査する
        for raw_id in mentioned_ids or []:
            # 整数化する
            uid = int(raw_id)
            # 依頼者や重複はスキップする
            if uid in seen:
                continue
            # 処理済みにする
            seen.add(uid)
            # メンション対象のメモを取る
            other = self.get_formatted_memories(
                uid,
                label=(
                    f"# Memory about user {uid} (mentioned). "
                    "Use these notes when answering questions about this user. "
                    "If empty/absent, say you do not know."
                ),
            )
            # 無ければ次へ（捏造防止のため空ブロックは出さない）
            if not other:
                continue
            # ブロックへ追加する
            blocks.append(other)
        # 何も無ければ None
        if not blocks:
            return None
        # ブロック間を空行で繋ぐ
        return "\n\n".join(blocks)
