# MOMOKA/utilities/help_view.py
# /help と /invite 用 Components V2 LayoutView（日英切替・ページング）。
from __future__ import annotations

import logging
from typing import Any, Dict, Optional, Tuple

import discord
from discord.ext import commands

from MOMOKA.utilities.donation import (
    donation_from_bot,
    help_donation_body,
    make_help_link_button,
)
from MOMOKA.utilities.locale import lang_from_discord_locale, pick_str
from MOMOKA.utilities.support_config import support_links_from_bot

# 後方互換: 他モジュールが help_view から import しても動くように再公開する
__all__ = (
    "HelpLayoutView",
    "InviteLayoutView",
    "lang_from_discord_locale",
    "resolve_invite_urls",
)

logger = logging.getLogger(__name__)

# ページ総数（0..7）
_HELP_PAGE_COUNT = 8

# 無効とみなす招待 URL プレースホルダ
_INVALID_INVITE_PLACEHOLDERS = frozenset(
    {
        "",
        "YOUR_BOT_INVITE_LINK_HERE",
        "HOGE_FUGA_PIYO",
    }
)


def _is_valid_invite_url(url: Optional[str]) -> bool:
    """招待 URL が実運用可能か判定する。"""
    # 空や非文字列は無効
    if not url or not isinstance(url, str):
        return False
    # 前後空白を除去する
    cleaned = url.strip()
    # http(s) で始まらなければリンクボタンに使えない
    if not cleaned.startswith("http"):
        return False
    # 既知プレースホルダは無効
    if cleaned in _INVALID_INVITE_PLACEHOLDERS:
        return False
    # YOUR_ を含む未設定値も無効
    if "YOUR_" in cleaned.upper():
        return False
    # ここまで来たら有効
    return True


def resolve_invite_urls(bot: commands.Bot) -> Tuple[str, str, str]:
    """bots.plana / bots.arona / bots.malkuth の invite_url を返す（無ければ空文字）。"""
    # config 辞書を取得する（無ければ空）
    config: Dict[str, Any] = getattr(bot, "config", None) or {}
    # bots セクションを読む
    bots = config.get("bots") or {}
    # PLANA エントリ
    plana = bots.get("plana") or {}
    # ARONA エントリ
    arona = bots.get("arona") or {}
    # MALKUTH エントリ
    malkuth = bots.get("malkuth") or {}
    # 各 invite_url（無ければ空）
    plana_url = str(plana.get("invite_url") or "").strip()
    arona_url = str(arona.get("invite_url") or "").strip()
    malkuth_url = str(malkuth.get("invite_url") or "").strip()
    # タプルで返す
    return plana_url, arona_url, malkuth_url


def _is_companion(bot: commands.Bot) -> bool:
    """companion（ARONA）ロールかどうか。"""
    # bot_role 属性を読む（未設定時は primary）
    return getattr(bot, "bot_role", "primary") == "companion"


def _is_tts_bot(bot: commands.Bot) -> bool:
    """Twitch 読み上げ専用（MALKUTH）ロールかどうか。"""
    # bot_role が tts なら読み上げ専用
    return getattr(bot, "bot_role", "primary") == "tts"


class HelpLayoutView(discord.ui.LayoutView):
    """ /help 用ページング LayoutView（Components V2・日英切替）。"""

    def __init__(
        self,
        bot: commands.Bot,
        *,
        page: int = 0,
        lang: str = "en",
    ) -> None:
        # 放置された操作用 UI を約10分後に無効化する
        super().__init__(timeout=600)
        # Bot 参照を保持する
        self.bot = bot
        # 招待 URL を config から解決する
        (
            self.plana_invite,
            self.arona_invite,
            self.malkuth_invite,
        ) = resolve_invite_urls(bot)
        # companion なら PLANA 誘導注記を出す
        self.is_companion = _is_companion(bot)
        # Twitch 読み上げ専用 Bot か
        self.is_tts = _is_tts_bot(bot)
        # 言語を正規化する（ja 以外は en）
        self.lang = "ja" if lang == "ja" else "en"
        # ページ番号を範囲内に正規化する
        self.page = max(0, min(int(page), _HELP_PAGE_COUNT - 1))
        # UI を組み立てる
        self._rebuild()

    def _rebuild(self) -> None:
        """現在ページ・言語の TextDisplay / ボタンを再構築する。"""
        # 既存アイテムを全部消す
        self.clear_items()
        # アクセント色（ティール系）
        accent = discord.Color.teal()
        # コンテナを作る
        container = discord.ui.Container(accent_color=accent)
        # ページ本文を取得する
        body = self._page_text(self.page)
        # TextDisplay で本文を載せる
        container.add_item(discord.ui.TextDisplay(body))
        # Overview のみ招待リンク行を付ける
        if self.page == 0:
            # 招待用 ActionRow
            invite_row = discord.ui.ActionRow()
            # ボタン追加有無フラグ
            has_invite_btn = False
            # PLANA 招待が有効ならリンクボタンを追加
            if _is_valid_invite_url(self.plana_invite):
                invite_row.add_item(
                    discord.ui.Button(
                        label="Invite PLANA",
                        style=discord.ButtonStyle.link,
                        url=self.plana_invite,
                        emoji="💌",
                    )
                )
                # 追加済みにする
                has_invite_btn = True
            # ARONA / MALKUTH 招待は PLANA と読み上げ Bot の help から案内する
            bot_role = getattr(self.bot, "bot_role", "primary")
            if bot_role != "companion" and _is_valid_invite_url(self.arona_invite):
                invite_row.add_item(
                    discord.ui.Button(
                        label="Invite ARONA",
                        style=discord.ButtonStyle.link,
                        url=self.arona_invite,
                        emoji="🎵",
                    )
                )
                # 追加済みにする
                has_invite_btn = True
            # MALKUTH 招待（companion からも Twitch 読み上げ用に案内する）
            if _is_valid_invite_url(self.malkuth_invite):
                invite_row.add_item(
                    discord.ui.Button(
                        label="Invite MALKUTH",
                        style=discord.ButtonStyle.link,
                        url=self.malkuth_invite,
                        emoji="🔊",
                    )
                )
                has_invite_btn = True
            # ボタンが1つ以上あれば行を載せる
            if has_invite_btn:
                container.add_item(invite_row)
            # 寄付（enabled 時は堂々と本文＋ボタン）
            donation = donation_from_bot(self.bot)
            if donation.enabled:
                # 選択言語の支援文を載せる
                container.add_item(
                    discord.ui.TextDisplay(help_donation_body(donation, self.lang))
                )
                # Ko-fi リンクボタン行
                donation_row = discord.ui.ActionRow()
                help_btn = make_help_link_button(donation)
                if help_btn is not None:
                    donation_row.add_item(help_btn)
                    container.add_item(donation_row)
        # 言語切替行（絵文字ボタン）
        lang_row = discord.ui.ActionRow()
        # 日本語ボタン（選択中は primary）
        ja_btn = discord.ui.Button(
            emoji="🇯🇵",
            style=(
                discord.ButtonStyle.primary
                if self.lang == "ja"
                else discord.ButtonStyle.secondary
            ),
            custom_id="help_lang_ja",
        )
        # コールバックを結ぶ
        ja_btn.callback = self._lang_ja_callback
        # 行に追加
        lang_row.add_item(ja_btn)
        # 英語ボタン（選択中は primary）
        en_btn = discord.ui.Button(
            emoji="🇺🇸",
            style=(
                discord.ButtonStyle.primary
                if self.lang == "en"
                else discord.ButtonStyle.secondary
            ),
            custom_id="help_lang_en",
        )
        # コールバックを結ぶ
        en_btn.callback = self._lang_en_callback
        # 行に追加
        lang_row.add_item(en_btn)
        # 言語行をコンテナへ
        container.add_item(lang_row)
        # Prev / Next 用 ActionRow
        nav_row = discord.ui.ActionRow()
        # 前へラベル（言語別）
        prev_label = "◀ 前へ" if self.lang == "ja" else "◀ Prev"
        # 前へボタン（先頭ページでは無効）
        prev_btn = discord.ui.Button(
            label=prev_label,
            style=discord.ButtonStyle.secondary,
            custom_id="help_prev",
            disabled=(self.page <= 0),
        )
        # コールバックを結ぶ
        prev_btn.callback = self._prev_callback
        # 行に追加
        nav_row.add_item(prev_btn)
        # ページ表示用の無効ボタン（ラベルのみ）
        page_btn = discord.ui.Button(
            label=f"{self.page + 1}/{_HELP_PAGE_COUNT}",
            style=discord.ButtonStyle.primary,
            custom_id="help_page_indicator",
            disabled=True,
        )
        # 行に追加
        nav_row.add_item(page_btn)
        # 次へラベル（言語別）
        next_label = "次へ ▶" if self.lang == "ja" else "Next ▶"
        # 次へボタン（最終ページでは無効）
        next_btn = discord.ui.Button(
            label=next_label,
            style=discord.ButtonStyle.secondary,
            custom_id="help_next",
            disabled=(self.page >= _HELP_PAGE_COUNT - 1),
        )
        # コールバックを結ぶ
        next_btn.callback = self._next_callback
        # 行に追加
        nav_row.add_item(next_btn)
        # ナビ行をコンテナへ
        container.add_item(nav_row)
        # ルートにコンテナを追加
        self.add_item(container)

    def _page_text(self, page: int) -> str:
        """ページ番号に応じた単一言語本文。"""
        # ページ分岐
        if page == 0:
            return self._overview_text()
        if page == 1:
            return self._llm_text()
        if page == 2:
            return self._music_download_text()
        if page == 3:
            return self._linkfix_text()
        if page == 4:
            return self._twitch_text()
        if page == 5:
            return self._more_plana_text()
        if page == 6:
            return self._utilities_text()
        return self._guidelines_text()

    def _overview_text(self) -> str:
        """Page 0: Overview（主要4機能を先頭に）。"""
        # Bot 表示名
        bot_name = self.bot.user.name if self.bot.user else "MOMOKA"
        # 日本語 Overview
        if self.lang == "ja":
            # companion 向け
            if self.is_tts:
                features = (
                    f"**この Bot（{bot_name} / MALKUTH）で使える機能**\n"
                    "1. **Twitch コメント読み上げ** — `/tts_setting` `/tts join` など\n"
                    "2. ユーティリティ — `/help`・`/invite`・`/dictionary`\n\n"
                    "**他 Bot**\n"
                    "• Discord チャンネル読み上げ・音楽・通知は **PLANA**\n"
                    "• LLM / 音楽のコンパニオンは **ARONA**\n"
                    "→ `/invite` から追加してください。"
                )
            elif self.is_companion:
                features = (
                    f"**この Bot（{bot_name} / ARONA）で使える機能**\n"
                    "1. **AI / LLM** — メンション・`/chat`\n"
                    "2. **Music** — `/play` など\n"
                    "3. ユーティリティ — `/help`・`/invite` など\n\n"
                    "**PLANA 専用（こちらでは使えません）**\n"
                    "• Link Fix（Embed）/ Twitch 配信通知 / メディアダウンロード / パーティ募集\n"
                    "• Discord TTS / 画像検索 / 地震通知 など\n"
                    "• Twitch コメント読み上げは **MALKUTH**\n"
                    "→ `/invite` から PLANA / MALKUTH を追加してください。"
                )
            else:
                # PLANA: 主要4つを先に
                features = (
                    f"**この Bot（{bot_name} / PLANA）の主な機能**\n"
                    "1. **AI / LLM** — メンション対話・ツール\n"
                    "2. **Music** — `/play` 再生 ＋ `/download_*` 取得\n"
                    "3. **Link Fix** — SNS の Embed を Fix URL で置換\n"
                    "4. **Twitch** — 配信開始の Discord 通知\n\n"
                    "ほか: Discord TTS / 画像検索 / 地震通知 など\n"
                    "Twitch コメント読み上げは **MALKUTH**"
                )
            # 表紙を返す
            return (
                "### 📜 MOMOKA Help — 概要\n"
                "**MOMOKA** は PLANA + ARONA + MALKUTH のマルチ Bot 基盤です。\n\n"
                f"{features}\n\n"
                "🇯🇵 / 🇺🇸 で言語切替  |  前へ / 次へ でページ移動"
            )
        # 英語 Overview
        if self.is_tts:
            features_en = (
                f"**Available on this bot ({bot_name} / MALKUTH)**\n"
                "1. **Twitch chat read-aloud** — `/tts_setting`, `/tts join`, …\n"
                "2. Utilities — `/help`, `/invite`, `/dictionary`\n\n"
                "**Other bots**\n"
                "• Discord TTS / music / alerts are on **PLANA**\n"
                "• LLM / music companion is **ARONA**\n"
                "→ Add them via `/invite`."
            )
        elif self.is_companion:
            features_en = (
                f"**Available on this bot ({bot_name} / ARONA)**\n"
                "1. **AI / LLM** — mention / `/chat`\n"
                "2. **Music** — `/play`, etc.\n"
                "3. Utilities — `/help`, `/invite`, …\n\n"
                "**PLANA-only (not on ARONA)**\n"
                "• Link Fix (Embed) / Twitch stream alerts / media download / party LFG\n"
                "• Discord TTS / image search / earthquake alerts, etc.\n"
                "• Twitch chat read-aloud is on **MALKUTH**\n"
                "→ Invite PLANA / MALKUTH via `/invite`."
            )
        else:
            features_en = (
                f"**Main features on this bot ({bot_name} / PLANA)**\n"
                "1. **AI / LLM** — mention chat & tools\n"
                "2. **Music** — `/play` plus `/download_*`\n"
                "3. **Link Fix** — replace SNS embeds with Fix URLs\n"
                "4. **Twitch** — Discord alerts when a stream goes live\n\n"
                "Also: Discord TTS / image search / earthquake alerts, …\n"
                "Twitch chat read-aloud is on **MALKUTH**"
            )
        return (
            "### 📜 MOMOKA Help — Overview\n"
            "**MOMOKA** is the multi-bot platform powering **PLANA**, **ARONA**, and **MALKUTH**.\n\n"
            f"{features_en}\n\n"
            "🇯🇵 / 🇺🇸 switch language  |  Prev / Next to browse pages"
        )

    def _llm_text(self) -> str:
        """Page 1: LLM。"""
        # companion 注記
        if self.lang == "ja":
            note = ""
            if self.is_tts:
                note = (
                    "\n\n⚠️ AI / LLM は **PLANA / ARONA** で使えます。"
                    "\n→ `/invite` から追加してください。"
                )
            elif self.is_companion:
                note = (
                    "\n\n⚠️ 画像生成などの高度ツールは **PLANA 専用**です。"
                    "\n→ `/invite` から PLANA を追加してください。"
                )
            return (
                "### 🤖 AI / LLM\n"
                "**使い方**\n"
                "• Bot をメンションして話しかける\n"
                "• Bot の返信にリプライで会話を続ける\n"
                "• **DM** ではメンション不要（平文で応答・履歴あり）\n"
                "• `/chat <message>` — メンションなしの単発対話（履歴なし）\n\n"
                "**コマンド**\n"
                "• `/switch-models` — チャンネルの AI モデル切替\n"
                "• `/switch-models-default-server` — サーバー既定モデル\n"
                "• `/clear_history` — 会話履歴リセット\n"
                "• `/memory add` `/memory list` `/memory clear` — 個人メモリの追記・一覧・全消去\n"
                "• `/switch-image-model` `/show-image-model` `/list-image-models`"
                " — 画像モデル（**PLANA**）\n"
                "• `/hotreload_llm_apikeys_and_models` — API キー・モデル再読込"
                "（Bot 運用者のみ）\n\n"
                "**メモ**\n"
                "• 対応モデルなら画像添付を認識できます\n"
                "• 履歴はチャンネル単位で保持されます（DM も同様）\n"
                "• 個人メモリはユーザー別。他ユーザーについて尋ねつつメンションしたときだけその人のメモを参照します\n"
                "• Agent ルーターが会話 / コーディング / コマンドを振り分けます"
                f"{note}"
            )
        note_en = ""
        if self.is_tts:
            note_en = (
                "\n\n⚠️ AI / LLM is available on **PLANA / ARONA**."
                "\n→ Add them via `/invite`."
            )
        elif self.is_companion:
            note_en = (
                "\n\n⚠️ Advanced tools such as image generation are **PLANA-only**."
                "\n→ Invite PLANA via `/invite`."
            )
        return (
            "### 🤖 AI / LLM\n"
            "**How to use**\n"
            "• Mention the bot to chat\n"
            "• Reply to bot messages to continue\n"
            "• **In DMs**, no mention needed (plain text replies with history)\n"
            "• `/chat <message>` — one-shot chat without mention (no history)\n\n"
            "**Commands**\n"
            "• `/switch-models` — switch channel AI model\n"
            "• `/switch-models-default-server` — server default model\n"
            "• `/clear_history` — reset conversation history\n"
            "• `/memory add` `/memory list` `/memory clear` — add/list/clear personal memory\n"
            "• `/switch-image-model` `/show-image-model` `/list-image-models`"
            " — image models (**PLANA**)\n"
            "• `/hotreload_llm_apikeys_and_models` — reload API keys / models"
            " (bot operators only)\n\n"
            "**Notes**\n"
            "• Vision-capable models can read attached images\n"
            "• History is kept per channel (same in DMs)\n"
            "• Personal memory is per-user; only looks up another user when you ask about them with an @mention\n"
            "• Agent router dispatches conversation / coding / command"
            f"{note_en}"
        )

    def _music_download_text(self) -> str:
        """Page 2: Music + Download。"""
        if self.lang == "ja":
            return (
                "### 🎵 Music / Download\n"
                "音楽再生は **PLANA / ARONA** 両方で利用できます。\n"
                "メディアダウンロードは **PLANA 専用**です。\n\n"
                "**再生**\n"
                "`/play <名前|URL>` — 再生 / キュー追加\n"
                "`/pause` `/resume` `/stop` `/skip` — 一時停止・再開・停止・スキップ\n"
                "`/seek <time>` `/volume <0-200>` — シーク・音量\n\n"
                "**キュー**\n"
                "`/queue` `/nowplaying` `/shuffle` `/clear` `/remove` `/loop`\n"
                "`/hotreload_yt_cookies` — cookie 再読込（Bot 運用者のみ）\n\n"
                "**ボイス**\n"
                "`/join` `/leave` — VC 接続・切断\n\n"
                "Now Playing: Pause / Skip / Stop（確認）/ Loop / QLoop / QShuffle。"
                "次曲があるときだけキュー表示（最大5曲＋ページング）。"
                "終了時は Queue Finished 等に差し替え、操作はグレーアウト（寄付リンクのみ有効）。\n\n"
                "**ダウンロード（PLANA）**\n"
                "• `/download_video <query>` — 動画取得 → Tunnel 一時共有（約 10 分で失効）\n"
                "• `/download_audio <query> <format>` — 音声抽出"
                "（mp3 / m4a / opus / flac / wav）"
            )
        return (
            "### 🎵 Music / Download\n"
            "Music works on **both PLANA and ARONA**.\n"
            "Media download is **PLANA-only**.\n\n"
            "**Playback**\n"
            "`/play <name|URL>` — play or enqueue\n"
            "`/pause` `/resume` `/stop` `/skip` — pause, resume, stop, skip\n"
            "`/seek <time>` `/volume <0-200>` — seek / volume\n\n"
            "**Queue**\n"
            "`/queue` `/nowplaying` `/shuffle` `/clear` `/remove` `/loop`\n"
            "`/hotreload_yt_cookies` — reload cookies (bot operators only)\n\n"
            "**Voice**\n"
            "`/join` `/leave` — join or leave VC\n\n"
            "Now Playing: Pause / Skip / Stop (confirm) / Loop / QLoop / QShuffle. "
            "Queue (up to 5 + paging) only when upcoming tracks exist. "
            "When finished: Queue Finished (etc.), controls greyed out (donation link stays). \n\n"
            "**Download (PLANA)**\n"
            "• `/download_video <query>` — fetch video → Tunnel temporary share (~10 min expiry)\n"
            "• `/download_audio <query> <format>` — extract audio "
            "(mp3 / m4a / opus / flac / wav)"
        )

    def _linkfix_text(self) -> str:
        """Page 3: Link Fix。"""
        if self.lang == "ja":
            note = ""
            if self.is_companion:
                note = (
                    "\n\n⚠️ Link Fix は **PLANA 専用**です。"
                    "\n→ `/invite` から PLANA を追加してください。"
                )
            return (
                "### 🔗 Link Fix（Embed）\n"
                "SNS の公式埋め込みを抑制し、Fix URL で引用置換します（**PLANA**）。\n"
                "デフォルト無効。設定は `/linkfix`（サーバー管理権限）。\n\n"
                "**一時スキップ**\n"
                "• `fxignore` を本文に含める / URL を `<>` で囲む"
                f"{note}"
            )
        note_en = ""
        if self.is_companion:
            note_en = (
                "\n\n⚠️ Link Fix is **PLANA-only**."
                "\n→ Invite PLANA via `/invite`."
            )
        return (
            "### 🔗 Link Fix (Embed)\n"
            "Suppresses original SNS embeds and quote-replies with Fix URLs "
            "(**PLANA**).\n"
            "Disabled by default. Manage via `/linkfix` (Manage Server).\n\n"
            "**Skip one message**\n"
            "• Include `fxignore`, or wrap the URL in `<>`"
            f"{note_en}"
        )

    def _twitch_text(self) -> str:
        """Page 4: Twitch（＋地震の短記）。"""
        if self.lang == "ja":
            note = ""
            if self.is_tts:
                note = (
                    "\n\n⚠️ 配信開始通知は **PLANA**、"
                    "コメント読み上げは **MALKUTH** です。"
                )
            elif self.is_companion:
                note = (
                    "\n\n⚠️ 通知機能は **PLANA 専用**です。"
                    "\n→ `/invite` から PLANA を追加してください。"
                )
            return (
                "### 📺 Twitch 配信開始通知\n"
                "指定チャンネルの配信開始を Discord に通知します（**PLANA**）。\n\n"
                "**コマンド**\n"
                "• `/twitch_set` — Twitch URL と通知先チャンネルを設定\n"
                "• `/twitch_remove` — 設定を削除\n"
                "• `/twitch_list` — 設定一覧\n"
                "• `/twitch_test` — テスト通知\n\n"
                "**その他の通知**\n"
                "地震・津波: `/earthquake_settings` `/earthquake_channel` `/earthquake_status` "
                "`/earthquake_help` など"
                f"{note}"
            )
        note_en = ""
        if self.is_tts:
            note_en = (
                "\n\n⚠️ Stream-start alerts are on **PLANA**;"
                " chat read-aloud is on **MALKUTH**."
            )
        elif self.is_companion:
            note_en = (
                "\n\n⚠️ Notifications are **PLANA-only**."
                "\n→ Invite PLANA via `/invite`."
            )
        return (
            "### 📺 Twitch stream-start alerts\n"
            "Posts to Discord when a watched channel goes live (**PLANA**).\n\n"
            "**Commands**\n"
            "• `/twitch_set` — set Twitch URL and Discord channel\n"
            "• `/twitch_remove` — remove a setting\n"
            "• `/twitch_list` — list settings\n"
            "• `/twitch_test` — send a test notification\n\n"
            "**Other notifications**\n"
            "Earthquake/tsunami: `/earthquake_settings` `/earthquake_channel` `/earthquake_status` "
            "`/earthquake_help`, …"
            f"{note_en}"
        )

    def _more_plana_text(self) -> str:
        """Page 5: その他 PLANA 機能（トラッカー除外）。"""
        if self.lang == "ja":
            note = ""
            if self.is_tts:
                note = (
                    "\n\nこの Bot では Twitch 読み上げコマンドを使います。"
                    "\nDiscord TTS・パーティ・画像検索は **PLANA** です。"
                )
            elif self.is_companion:
                note = (
                    "\n\n⚠️ このページの Discord TTS 等は **PLANA 専用**です。"
                    " Twitch 読み上げは **MALKUTH** です。"
                    "\n→ `/invite` から追加してください。"
                )
            return (
                "### 🧩 その他（PLANA）\n"
                "**TTS（Discord 読み上げ / PLANA）**\n"
                "• `/say` — テキスト読み上げ\n"
                "• `/tts join` — VC 参加＋チャンネル読み上げ（退出まで）\n"
                "• `/tts leave` — 読み上げを止めて VC 退出\n"
                "• `/speech enable|disable|skip` — チャンネル読み上げ\n"
                "• `/tts volume` `/autojoin` `/dictionary`\n\n"
                "**Twitch コメント読み上げ（MALKUTH）**\n"
                "• `/tts_setting` — Twitch 連携。配信中に VC へ入るとコメント読み上げ\n"
                "• `/tts join|autojoin|stop|leave|status|skip` — 読み上げ操作\n"
                "• PLANA / ARONA と同じ VC に入れます\n\n"
                "**パーティ募集（4人）**\n"
                "• `/party create` — 募集作成（公開カード＋参加/退出）\n"
                "• `/party modify` `/party delete` — メモ編集・作成者削除\n"
                "• `/party list` — 一覧（規定は本人のみ）\n"
                "• `/party board` `/party board-delete` — 掲示板の設置・削除\n"
                "• 毎週日曜 0:00（JST）に全サーバーの募集を解散\n\n"
                "**画像検索**\n"
                "• `/meow` `/yandere-safe` `/danbooru-safe`\n\n"
                f"{note}"
            )
        note_en = ""
        if self.is_tts:
            note_en = (
                "\n\nThis bot handles Twitch chat read-aloud."
                "\nDiscord TTS, party LFG, and image search are on **PLANA**."
            )
        elif self.is_companion:
            note_en = (
                "\n\n⚠️ Discord TTS and similar features on this page are **PLANA-only**."
                " Twitch chat read-aloud is on **MALKUTH**."
                "\n→ Add them via `/invite`."
            )
        return (
            "### 🧩 More (PLANA)\n"
            "**TTS (Discord / PLANA)**\n"
            "• `/say` — speak text\n"
            "• `/tts join` — join VC + channel read-aloud until leave\n"
            "• `/tts leave` — stop read-aloud and leave VC\n"
            "• `/speech enable|disable|skip` — channel read-aloud\n"
            "• `/tts volume` `/autojoin` `/dictionary`\n\n"
            "**Twitch chat read-aloud (MALKUTH)**\n"
            "• `/tts_setting` — link Twitch; live chat is read when you are in VC\n"
            "• `/tts join|autojoin|stop|leave|status|skip` — read-aloud controls\n"
            "• May share a VC with PLANA / ARONA\n\n"
            "**Party LFG (4 players)**\n"
            "• `/party create` — create a party (public card + join/leave)\n"
            "• `/party modify` `/party delete` — edit note / creator delete\n"
            "• `/party list` — list parties (ephemeral by default)\n"
            "• `/party board` `/party board-delete` — place or remove the board\n"
            "• All parties disband every Sunday 00:00 (JST)\n\n"
            "**Image search**\n"
            "• `/meow` `/yandere-safe` `/danbooru-safe`\n\n"
            f"{note_en}"
        )

    def _utilities_text(self) -> str:
        """Page 6: Utilities。"""
        if self.lang == "ja":
            return (
                "### 🛠️ ユーティリティ\n"
                "**招待・サポート**\n"
                "• `/invite` — PLANA / ARONA / MALKUTH の招待リンク\n"
                "• `/updates` — GitHub コミット履歴（Components V2・5件ページング）\n"
                "• `/feedback` — 不具合・要望を Modal から送信\n"
                "• `/support` — 開発者への連絡方法\n"
                "• Overview の Ko-fi — サーバー代の支援\n\n"
                "**情報・その他**\n"
                "• `/language user` — 自分の UI 言語（ja / en / auto）\n"
                "• `/language guild` — サーバー全体の UI 言語（サーバー管理）\n"
                "• `/latex` — LaTeX風数式をPNG化（matplotlib mathtext）\n"
                "• `/gacha` `/serverinfo` `/userinfo` `/avatar`\n"
                "• `/help` — このパネル（🇯🇵/🇺🇸・ページング）"
            )
        return (
            "### 🛠️ Utilities\n"
            "**Invite & support**\n"
            "• `/invite` — PLANA / ARONA / MALKUTH invite links\n"
            "• `/updates` — GitHub commit history (Components V2, 5 per page)\n"
            "• `/feedback` — bug/request via Modal\n"
            "• `/support` — how to contact developers\n"
            "• Ko-fi on Overview — server-cost support\n\n"
            "**Info & other**\n"
            "• `/language user` — your UI language (ja / en / auto)\n"
            "• `/language guild` — server-wide UI language (Manage Server)\n"
            "• `/latex` — LaTeX-like math to PNG (matplotlib mathtext)\n"
            "• `/gacha` `/serverinfo` `/userinfo` `/avatar`\n"
            "• `/help` — this panel (🇯🇵/🇺🇸 + paging)"
        )

    def _guidelines_text(self) -> str:
        """Page 7: Guidelines。"""
        # リポジトリ URL（無ければ行ごと省略）
        repo_url = support_links_from_bot(self.bot).repository_url
        # リポジトリ行（設定があるときだけ）
        repo_line_ja = f"\n\nリポジトリ: {repo_url}" if repo_url else ""
        # 英語も同様
        repo_line_en = f"\n\nRepository: {repo_url}" if repo_url else ""
        if self.lang == "ja":
            if self.is_tts:
                role_note = (
                    "\n\n**MALKUTH について**\n"
                    "Twitch コメント読み上げ専用です。\n"
                    "Discord TTS と配信通知は PLANA、LLM / 音楽は PLANA / ARONA です。"
                )
            elif self.is_companion:
                role_note = (
                    "\n\n**ARONA について**\n"
                    "Link Fix・Twitch 通知・Discord TTS・画像検索・通知・パーティ募集などは **PLANA 専用**です。\n"
                    "Twitch コメント読み上げは **MALKUTH** です。\n"
                    "`/invite` または Overview の招待ボタンから追加してください。"
                )
            else:
                role_note = (
                    "\n\n**PLANA / ARONA / MALKUTH**\n"
                    "高度機能の多くは PLANA で提供されます。\n"
                    "ARONA は LLM + 音楽中心のコンパニオンです。\n"
                    "MALKUTH は Twitch コメント読み上げ専用です。"
                )
            return (
                "### 📋 ガイドライン\n"
                "**お願い**\n"
                "• 法令・Discord ToS・サーバー規則を守ってください\n"
                "• 個人情報や秘密情報をむやみに送らないでください\n"
                "• AI の回答は誤る可能性があります。重要判断は自己責任で\n"
                "• 生成コンテンツの公開・商用利用は各モデル規約に従ってください"
                f"{role_note}{repo_line_ja}"
            )
        if self.is_tts:
            role_note_en = (
                "\n\n**About MALKUTH**\n"
                "Dedicated to Twitch chat read-aloud.\n"
                "Discord TTS and stream alerts are on PLANA; LLM / music are on PLANA / ARONA."
            )
        elif self.is_companion:
            role_note_en = (
                "\n\n**About ARONA**\n"
                "Link Fix, Twitch alerts, Discord TTS, image search, notifications, and party LFG "
                "are **PLANA-only**.\n"
                "Twitch chat read-aloud is on **MALKUTH**.\n"
                "Invite them from `/invite` or the Overview buttons."
            )
        else:
            role_note_en = (
                "\n\n**PLANA / ARONA / MALKUTH**\n"
                "Most advanced features are on PLANA.\n"
                "ARONA is a companion focused on LLM + music.\n"
                "MALKUTH is dedicated to Twitch chat read-aloud."
            )
        return (
            "### 📋 Guidelines\n"
            "**Please**\n"
            "• Follow laws, Discord ToS, and your server rules\n"
            "• Do not share personal or confidential data casually\n"
            "• AI output can be wrong; verify critical decisions yourself\n"
            "• Follow each model provider's terms for generated content"
            f"{role_note_en}{repo_line_en}"
        )

    async def _lang_ja_callback(self, interaction: discord.Interaction) -> None:
        """日本語に切り替えてメッセージを編集する。"""
        # 既に日本語なら応答だけ
        if self.lang == "ja":
            await interaction.response.defer()
            return
        # 言語を日本語にする
        self.lang = "ja"
        # UI を組み直す
        self._rebuild()
        # 元メッセージを更新する
        await interaction.response.edit_message(view=self)

    async def _lang_en_callback(self, interaction: discord.Interaction) -> None:
        """英語に切り替えてメッセージを編集する。"""
        # 既に英語なら応答だけ
        if self.lang == "en":
            await interaction.response.defer()
            return
        # 言語を英語にする
        self.lang = "en"
        # UI を組み直す
        self._rebuild()
        # 元メッセージを更新する
        await interaction.response.edit_message(view=self)

    async def _prev_callback(self, interaction: discord.Interaction) -> None:
        """前ページへ移動してメッセージを編集する。"""
        # 先頭なら何もしない
        if self.page <= 0:
            # 応答だけ返す
            await interaction.response.defer()
            return
        # ページを1つ戻す
        self.page -= 1
        # UI を組み直す
        self._rebuild()
        # 元メッセージを view のみで更新する（V2 は embed 併用不可）
        await interaction.response.edit_message(view=self)

    async def _next_callback(self, interaction: discord.Interaction) -> None:
        """次ページへ移動してメッセージを編集する。"""
        # 末尾なら何もしない
        if self.page >= _HELP_PAGE_COUNT - 1:
            # 応答だけ返す
            await interaction.response.defer()
            return
        # ページを1つ進める
        self.page += 1
        # UI を組み直す
        self._rebuild()
        # 元メッセージを view のみで更新する
        await interaction.response.edit_message(view=self)


class InviteLayoutView(discord.ui.LayoutView):
    """ /invite 用 LayoutView（PLANA / ARONA / MALKUTH リンク）。"""

    def __init__(self, bot: commands.Bot, *, lang: str = "en") -> None:
        # 放置された操作用 UI を約10分後に無効化する
        super().__init__(timeout=600)
        # Bot 参照
        self.bot = bot
        # UI 言語を正規化する
        self.lang = "ja" if lang == "ja" else "en"
        # 招待 URL 解決
        (
            self.plana_invite,
            self.arona_invite,
            self.malkuth_invite,
        ) = resolve_invite_urls(bot)
        # ARONA 招待は companion 以外から案内する
        self.show_arona = getattr(bot, "bot_role", "primary") != "companion"
        # UI 構築
        self._rebuild()

    def _rebuild(self) -> None:
        """本文とリンクボタンを組み立てる。"""
        # クリア
        self.clear_items()
        # 有効判定
        plana_ok = _is_valid_invite_url(self.plana_invite)
        arona_ok = self.show_arona and _is_valid_invite_url(self.arona_invite)
        malkuth_ok = _is_valid_invite_url(self.malkuth_invite)
        # 本文（単一言語）
        if plana_ok or arona_ok or malkuth_ok:
            body = pick_str(
                self.lang,
                ja=(
                    "### 💌 Bot を招待\n"
                    "下のボタンから Bot をサーバーに招待できます。\n\n"
                    "• **PLANA** — メイン機能\n"
                    "• **ARONA** — コンパニオン（任意）\n"
                    "• **MALKUTH** — Twitch コメント読み上げ（任意）"
                ),
                en=(
                    "### 💌 Invite bots\n"
                    "Use the buttons below to invite bots to your server.\n\n"
                    "• **PLANA** — Main features\n"
                    "• **ARONA** — Optional companion\n"
                    "• **MALKUTH** — Optional Twitch chat read-aloud"
                ),
            )
        else:
            body = pick_str(
                self.lang,
                ja=(
                    "### 💌 招待\n"
                    "招待 URL が `bots.*.invite_url` に"
                    "正しく設定されていません。管理者にご連絡ください。"
                ),
                en=(
                    "### 💌 Invite\n"
                    "Invite URLs are not set correctly in "
                    "`bots.*.invite_url`. "
                    "Please contact the bot administrator."
                ),
            )
        # コンテナ
        container = discord.ui.Container(accent_color=discord.Color.og_blurple())
        # 本文
        container.add_item(discord.ui.TextDisplay(body))
        # リンク行
        if plana_ok or arona_ok or malkuth_ok:
            row = discord.ui.ActionRow()
            # PLANA
            if plana_ok:
                row.add_item(
                    discord.ui.Button(
                        label=pick_str(
                            self.lang,
                            ja="PLANA を招待",
                            en="Invite PLANA",
                        ),
                        style=discord.ButtonStyle.link,
                        url=self.plana_invite,
                        emoji="💌",
                    )
                )
            # ARONA（companion 以外）
            if arona_ok:
                row.add_item(
                    discord.ui.Button(
                        label=pick_str(
                            self.lang,
                            ja="ARONA を招待",
                            en="Invite ARONA",
                        ),
                        style=discord.ButtonStyle.link,
                        url=self.arona_invite,
                        emoji="🎵",
                    )
                )
            # MALKUTH
            if malkuth_ok:
                row.add_item(
                    discord.ui.Button(
                        label=pick_str(
                            self.lang,
                            ja="MALKUTH を招待",
                            en="Invite MALKUTH",
                        ),
                        style=discord.ButtonStyle.link,
                        url=self.malkuth_invite,
                        emoji="🔊",
                    )
                )
            # 行を載せる
            container.add_item(row)
        # ルートへ
        self.add_item(container)
