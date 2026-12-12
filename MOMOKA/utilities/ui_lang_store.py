# MOMOKA/utilities/ui_lang_store.py
# ユーザー単位の UI 言語オーバーライド（ja / en）を SettingsDB に保存する。
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, Optional

from MOMOKA.storage import NS_USER_UI_LANG, resolve_settings_db

logger = logging.getLogger(__name__)

# 許容する明示言語（auto は未保存＝カスケード）
_ALLOWED_LANGS = frozenset({"ja", "en"})

# プロセス共通ストア（resolve 経路から参照する）
_default_store: Optional["UiLangStore"] = None


class UiLangStore:
    """data/momoka.db の user_ui_lang を扱うストア。"""

    def __init__(self, bot: Any = None) -> None:
        # SettingsDB（bot 注入 or デフォルト）
        self.settings_db = resolve_settings_db(bot)
        # user_id 文字列 → ja/en
        self._data: Dict[str, str] = {}
        # 同時更新を直列化する
        self._lock = asyncio.Lock()
        # 初回読込
        self.load()

    def load(self) -> None:
        """DB から読み込む。無ければ空。"""
        try:
            # namespace から生データを取る
            raw = self.settings_db.load(NS_USER_UI_LANG)
            # 無ければ空 dict
            if raw is None:
                self._data = {}
                return
            # dict でなければ空
            if not isinstance(raw, dict):
                self._data = {}
                return
            # 許容言語だけ残す
            cleaned: Dict[str, str] = {}
            # 各エントリを検証する
            for key, value in raw.items():
                # 言語コードを正規化する
                lang = str(value).strip().lower() if value is not None else ""
                # ja/en 以外は無視する
                if lang not in _ALLOWED_LANGS:
                    continue
                # user_id を文字列キーで保持する
                cleaned[str(key)] = lang
            # 検証済みを採用する
            self._data = cleaned
        except Exception as exc:  # noqa: BLE001
            # 壊れていればログして空にする
            logger.error("Failed to load user_ui_lang: %s", exc)
            self._data = {}

    def get(self, user_id: int) -> Optional[str]:
        """ユーザーの明示 UI 言語（無ければ None＝auto）。"""
        # キーを文字列にする
        return self._data.get(str(user_id))

    async def set(self, user_id: int, lang: Optional[str]) -> str:
        """
        UI 言語を保存する。
        lang が None / auto なら削除してカスケードへ戻す。
        返り値は実際に有効なモード（ja / en / auto）。
        """
        # 正規化用の生文字列
        raw = (lang or "").strip().lower()
        # auto / 空はオーバーライド解除
        clear = raw in ("", "auto", "none", "default")
        # 明示言語として受理するか
        if not clear and raw not in _ALLOWED_LANGS:
            # 不正値は例外にする（コマンド側で事前検証する想定）
            raise ValueError(f"unsupported ui lang: {lang!r}")
        # 更新と保存を一続きの排他処理にする
        async with self._lock:
            # キー
            key = str(user_id)
            # 解除ならキャッシュから落とす
            if clear:
                self._data.pop(key, None)
                # 当該ユーザーだけ削除相当で保存する
                await self.settings_db.save_async(NS_USER_UI_LANG, {key: None})
                # モード名を返す
                return "auto"
            # 明示言語をキャッシュへ書く
            self._data[key] = raw
            # 当該ユーザーだけ upsert する
            await self.settings_db.save_async(NS_USER_UI_LANG, {key: raw})
            # 設定した言語を返す
            return raw


def get_ui_lang_store(bot: Any = None) -> UiLangStore:
    """プロセス共通の UiLangStore を返す。"""
    # 共有インスタンスを更新する
    global _default_store
    # 未作成なら作る
    if _default_store is None:
        _default_store = UiLangStore(bot)
    # 共有ストアを返す
    return _default_store
