# MOMOKA/utilities/ui_lang_store.py
# ユーザー／ギルド単位の UI 言語オーバーライド（ja / en）を SettingsDB に保存する。
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional

from MOMOKA.storage import NS_GUILD_UI_LANG, NS_USER_UI_LANG, resolve_settings_db

logger = logging.getLogger(__name__)

# 許容する明示言語（auto は未保存＝カスケード）
_ALLOWED_LANGS = frozenset({"ja", "en"})

# プロセス共通ストア（resolve 経路から参照する）
_default_store: Optional["UiLangStore"] = None


def _normalize_mode(lang: Optional[str]) -> tuple[bool, str]:
    """
    入力を (clear, code) に正規化する。
    clear=True なら auto（削除）、False なら ja/en。
    """
    # 正規化用の生文字列
    raw = (lang or "").strip().lower()
    # auto / 空はオーバーライド解除
    if raw in ("", "auto", "none", "default"):
        return True, "auto"
    # 明示言語として受理するか
    if raw not in _ALLOWED_LANGS:
        # 不正値は例外にする（コマンド側で事前検証する想定）
        raise ValueError(f"unsupported ui lang: {lang!r}")
    # 明示言語
    return False, raw


def _clean_lang_map(raw: Any) -> Dict[str, str]:
    """DB 生データから許容言語だけを残す。"""
    # dict でなければ空
    if not isinstance(raw, dict):
        return {}
    # 許容言語だけ残す
    cleaned: Dict[str, str] = {}
    # 各エントリを検証する
    for key, value in raw.items():
        # 言語コードを正規化する
        lang = str(value).strip().lower() if value is not None else ""
        # ja/en 以外は無視する
        if lang not in _ALLOWED_LANGS:
            continue
        # id を文字列キーで保持する
        cleaned[str(key)] = lang
    # 検証済みを返す
    return cleaned


class UiLangStore:
    """data/momoka.db の user_ui_lang / guild_ui_lang を扱うストア。"""

    def __init__(self, bot: Any = None) -> None:
        # SettingsDB（bot 注入 or デフォルト）
        self.settings_db = resolve_settings_db(bot)
        # user_id 文字列 → ja/en
        self._users: Dict[str, str] = {}
        # guild_id 文字列 → ja/en
        self._guilds: Dict[str, str] = {}
        # 同時更新を直列化する
        self._lock = asyncio.Lock()
        # 初回読込
        self.load()

    def load(self) -> None:
        """DB からユーザー／ギルド上書きを読み込む。"""
        try:
            # ユーザー上書きを読む
            self._users = _clean_lang_map(
                self.settings_db.load(NS_USER_UI_LANG)
            )
        except Exception as exc:  # noqa: BLE001
            # 壊れていればログして空にする
            logger.error("Failed to load user_ui_lang: %s", exc)
            self._users = {}
        try:
            # ギルド上書きを読む
            self._guilds = _clean_lang_map(
                self.settings_db.load(NS_GUILD_UI_LANG)
            )
        except Exception as exc:  # noqa: BLE001
            # 壊れていればログして空にする
            logger.error("Failed to load guild_ui_lang: %s", exc)
            self._guilds = {}

    def get_user(self, user_id: int) -> Optional[str]:
        """ユーザーの明示 UI 言語（無ければ None＝auto）。"""
        # キーを文字列にする
        return self._users.get(str(user_id))

    def get(self, user_id: int) -> Optional[str]:
        """後方互換: get_user と同じ。"""
        # 旧 API 名を維持する
        return self.get_user(user_id)

    def get_guild(self, guild_id: int) -> Optional[str]:
        """ギルドの明示 UI 言語（無ければ None＝auto）。"""
        # キーを文字列にする
        return self._guilds.get(str(guild_id))

    async def set_user(self, user_id: int, lang: Optional[str]) -> str:
        """ユーザー UI 言語を保存する。返り値は ja / en / auto。"""
        # 入力を正規化する
        clear, mode = _normalize_mode(lang)
        # 更新と保存を一続きの排他処理にする
        async with self._lock:
            # キー
            key = str(user_id)
            # 解除ならキャッシュから落とす
            if clear:
                self._users.pop(key, None)
                # 当該ユーザーだけ削除相当で保存する
                await self.settings_db.save_async(NS_USER_UI_LANG, {key: None})
                # モード名を返す
                return "auto"
            # 明示言語をキャッシュへ書く
            self._users[key] = mode
            # 当該ユーザーだけ upsert する
            await self.settings_db.save_async(NS_USER_UI_LANG, {key: mode})
            # 設定した言語を返す
            return mode

    async def set(self, user_id: int, lang: Optional[str]) -> str:
        """後方互換: set_user と同じ。"""
        # 旧 API 名を維持する
        return await self.set_user(user_id, lang)

    async def set_guild(self, guild_id: int, lang: Optional[str]) -> str:
        """ギルド UI 言語を保存する。返り値は ja / en / auto。"""
        # 入力を正規化する
        clear, mode = _normalize_mode(lang)
        # 更新と保存を一続きの排他処理にする
        async with self._lock:
            # キー
            key = str(guild_id)
            # 解除ならキャッシュから落とす
            if clear:
                self._guilds.pop(key, None)
                # 当該ギルドだけ削除相当で保存する
                await self.settings_db.save_async(NS_GUILD_UI_LANG, {key: None})
                # モード名を返す
                return "auto"
            # 明示言語をキャッシュへ書く
            self._guilds[key] = mode
            # 当該ギルドだけ upsert する
            await self.settings_db.save_async(NS_GUILD_UI_LANG, {key: mode})
            # 設定した言語を返す
            return mode


def get_ui_lang_store(bot: Any = None) -> UiLangStore:
    """プロセス共通の UiLangStore を返す。"""
    # 共有インスタンスを更新する
    global _default_store
    # 未作成なら作る
    if _default_store is None:
        _default_store = UiLangStore(bot)
    # 共有ストアを返す
    return _default_store
