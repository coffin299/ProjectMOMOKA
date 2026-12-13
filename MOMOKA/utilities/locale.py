# MOMOKA/utilities/locale.py
# Components V2 / Modal 用 UI 言語解決
# （user override → guild override → app locale → Discord guild locale → en）。
from __future__ import annotations

from typing import Any, Optional

import discord


def lang_from_discord_locale(locale: Any) -> str:
    """Discord locale から UI 用言語コード（ja / en）を返す。"""
    # 未指定は英語へフォールバックする
    if locale is None:
        return "en"
    # Locale enum 等は value を優先する
    raw = getattr(locale, "value", None)
    # value が無ければ文字列化する
    key = str(raw if raw is not None else locale).strip().lower()
    # 空文字は未取得扱いとする
    if not key:
        return "en"
    # ja* なら日本語
    if key.startswith("ja"):
        return "ja"
    # それ以外は英語
    return "en"


def resolve_ui_lang(
    *,
    app_locale: Any = None,
    guild_locale: Any = None,
) -> str:
    """app locale → guild locale → en の順で UI 言語を決める。"""
    # app locale が取れたらそれを最優先する（非 ja でも guild へは落とさない）
    if app_locale is not None and str(
        getattr(app_locale, "value", app_locale) or ""
    ).strip():
        return lang_from_discord_locale(app_locale)
    # guild locale があれば次に使う
    if guild_locale is not None and str(
        getattr(guild_locale, "value", guild_locale) or ""
    ).strip():
        return lang_from_discord_locale(guild_locale)
    # どちらも無ければ英語
    return "en"


def _ui_lang_store():
    """UiLangStore を遅延取得する（循環 import 回避）。"""
    # 循環 import を避けるため遅延 import する
    from MOMOKA.utilities.ui_lang_store import get_ui_lang_store

    # 共有ストアを返す
    return get_ui_lang_store()


def _user_ui_lang_override(user_id: Optional[int]) -> Optional[str]:
    """/language user で保存したユーザー上書き（無ければ None）。"""
    # user_id が無ければ上書きなし
    if user_id is None:
        return None
    try:
        # ストアから明示言語を読む
        return _ui_lang_store().get_user(int(user_id))
    except Exception:  # noqa: BLE001
        # ストア障害時はカスケードへフォールバックする
        return None


def _guild_ui_lang_override(guild_id: Optional[int]) -> Optional[str]:
    """/language guild で保存したギルド上書き（無ければ None）。"""
    # guild_id が無ければ上書きなし
    if guild_id is None:
        return None
    try:
        # ストアから明示言語を読む
        return _ui_lang_store().get_guild(int(guild_id))
    except Exception:  # noqa: BLE001
        # ストア障害時はカスケードへフォールバックする
        return None


def resolve_interaction_lang(interaction: discord.Interaction) -> str:
    """Interaction から UI 言語を解決する（user → guild → app → Discord → en）。"""
    # 実行ユーザーの上書きを最優先する
    override = _user_ui_lang_override(
        getattr(getattr(interaction, "user", None), "id", None)
    )
    # 明示設定があればそれを返す
    if override:
        return override
    # ギルド上書きを次に見る
    guild = getattr(interaction, "guild", None)
    guild_override = _guild_ui_lang_override(getattr(guild, "id", None))
    # ギルド明示設定があればそれを返す
    if guild_override:
        return guild_override
    # クライアント言語（app locale）
    app_locale = getattr(interaction, "locale", None)
    # Discord のギルド優先言語
    guild_locale = getattr(guild, "preferred_locale", None) if guild else None
    # カスケードで決める
    return resolve_ui_lang(app_locale=app_locale, guild_locale=guild_locale)


def resolve_guild_lang(guild: Optional[discord.Guild]) -> str:
    """ギルドから UI 言語を解決する（guild override → Discord preferred → en）。"""
    # ギルドが無ければ英語
    if guild is None:
        return "en"
    # /language guild の上書きを最優先する
    override = _guild_ui_lang_override(getattr(guild, "id", None))
    # 明示設定があればそれを返す
    if override:
        return override
    # preferred_locale を読む
    return resolve_ui_lang(guild_locale=getattr(guild, "preferred_locale", None))


def resolve_message_lang(message: discord.Message) -> str:
    """メッセージ起点 UI の言語を解決する（user → guild override → Discord → en）。"""
    # 投稿者の上書きを最優先する
    author = getattr(message, "author", None)
    override = _user_ui_lang_override(getattr(author, "id", None))
    # 明示設定があればそれを返す
    if override:
        return override
    # 無ければギルド言語へ落とす（guild override 込み）
    return resolve_guild_lang(getattr(message, "guild", None))


def pick_str(lang: str, *, ja: str, en: str) -> str:
    """lang に応じて日英どちらかの文字列を返す。"""
    # ja 以外はすべて en 扱い
    return ja if lang == "ja" else en
