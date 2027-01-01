<div align="center">

![Moe Counter](https://count.getloli.com/@prjMOMOKAGitHub?name=prjMOMOKAGitHub&theme=green&padding=7&offset=0&align=top&scale=1&pixelated=1&darkmode=0)

# MOMOKA

**JA:** 多機能 Discord ボット — PLANA（主）+ ARONA（コンパニオン）+ MALKUTH（Twitch 読み上げ）。AIチャット・音楽・読み上げ・通知・Link Fix・画像生成（Modal GPU）など。  
**EN:** Multi-functional Discord bot — PLANA (primary) + ARONA (companion) + MALKUTH (Twitch chat read-aloud). AI chat, music, TTS, notifications, Link Fix, image generation (Modal GPU), and more.

[![Website](https://img.shields.io/badge/Website-coffin299.github.io-1c1917?style=for-the-badge)](https://coffin299.github.io/ProjectMOMOKA/)
[![Invite PLANA](https://img.shields.io/badge/Invite%20PLANA-24/7%20Online-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.com/oauth2/authorize?client_id=1031673203774464160)

</div>

<div align="center">

![Python](https://img.shields.io/badge/python-3.11-blue.svg)
![discord.py](https://img.shields.io/badge/discord.py-2.7+-blue.svg)
![License](https://img.shields.io/badge/license-AGPL--3.0-blue.svg)
[![Ask DeepWiki](https://deepwiki.com/badge.svg)](https://deepwiki.com/coffin299/ProjectMOMOKA)
[![Discord](https://img.shields.io/discord/1305004687921250436?logo=discord&logoColor=white&label=Discord&color=5865F2)](https://discord.gg/H79HKKqx3s)
[![Discord Bots](https://top.gg/api/widget/servers/1031673203774464160.svg)](https://top.gg/bot/1031673203774464160)
[![Discord App Directory](https://img.shields.io/badge/Discord-App%20Directory-5865F2?logo=discord&logoColor=white)](https://discord.com/discovery/applications/1031673203774464160)

</div>

<div align="center">

[🇯🇵 日本語詳細](docs/README_ja.md) · [🇺🇸 English docs](docs/README_en.md) · [Website](https://coffin299.github.io/ProjectMOMOKA/) · [FAQ](https://coffin299.github.io/ProjectMOMOKA/faq/) · [Terms](https://coffin299.github.io/ProjectMOMOKA/terms/) · [Privacy](https://coffin299.github.io/ProjectMOMOKA/privacy/)

</div>

---

## まず使う / Get started

**JA:** 公開ホストのボットを招待するだけで使えます。セットアップ不要です。  
**EN:** Just invite the hosted bots — no setup required.

1. **[Invite PLANA](https://discord.com/oauth2/authorize?client_id=1031673203774464160)**  
   **JA:** フル機能 · **EN:** full feature set
2. **ARONA（任意）** — **JA:** PLANA の `/help` または `/invite` から追加 · **EN:** add via PLANA `/help` or `/invite`
3. **MALKUTH（任意）** — **JA:** Twitch コメント読み上げ。`/help` または `/invite` から追加 · **EN:** Twitch chat read-aloud; add via `/help` or `/invite`
4. サーバーで `/help`、または [コマンド一覧](https://coffin299.github.io/ProjectMOMOKA/commands/)  
   **EN:** Run `/help` in your server, or see the [command list](https://coffin299.github.io/ProjectMOMOKA/commands/)

サポート/Support — [Discord](https://discord.gg/H79HKKqx3s) · DM [coffin299](https://discord.com/users/270446628622696449) · [FAQ](https://coffin299.github.io/ProjectMOMOKA/faq/)  

---

## What is MOMOKA? / MOMOKA とは

**JA:** **MOMOKA** はプロジェクト名です。実際に動く Discord ボットは **PLANA**（プライマリ）、**ARONA**（コンパニオン）、**MALKUTH**（Twitch 読み上げ）の3体です。  
**EN:** **MOMOKA** is the project name. The Discord bots are **PLANA** (primary), **ARONA** (companion), and **MALKUTH** (Twitch chat read-aloud).

| Bot | JA | EN |
|-----|----|----|
| **PLANA** | LLM・音楽・Discord TTS・画像・通知・tracker・パーティ募集・Link Fix・メディアDL・utilities | LLM, music, Discord TTS, images, notifications, trackers, party LFG, Link Fix, media download, utilities |
| **ARONA** | LLM・音楽・slash。TTS/画像/通知/tracker/パーティ/Link Fix は PLANA へ誘導（`/help`・`/invite` から任意追加） | LLM, music, slash. TTS / images / notifications / trackers / party / Link Fix redirect to PLANA (optional via `/help` / `/invite`) |
| **MALKUTH** | Twitch コメント読み上げ専用。PLANA / ARONA と同じ VC に入れる（`/help`・`/invite` から任意追加） | Twitch chat read-aloud only. May share a VC with PLANA / ARONA (optional via `/help` / `/invite`) |

---

## AI Chat (LLM) / AI対話

**JA:** `@PLANA` / `@ARONA` をメンションして会話を始め、リプライで会話を続けられます。  
**EN:** Mention `@PLANA` / `@ARONA` to start a conversation, then keep chatting with replies.

- **JA:** 複数モデル対応（OpenAI、Gemini、NVIDIA NIM、OpenRouter、Numes など） · **EN:** Multiple models (OpenAI, Gemini, NVIDIA NIM, OpenRouter, Numes, and more)
- **JA:** 会話履歴、Web検索、画像理解（対応モデル）。画像は収集段階で枚数・バイト予算を掛け、深い返信チェーンの古い画像は取得しない · **EN:** Conversation history, web search, and image understanding (supported models). Images are budgeted at collection time; older turns in a deep reply chain are not downloaded

![AI Chat](https://coffin299.github.io/ProjectMOMOKA/assets/images/conversation.png)

*JA: メンションで開始、リプライで継続 — マルチモデルでサーバー内に返信します。*  
*EN: Mention to start, then reply to keep going — multi-model replies in your server.*

---

## Music Playback / 音楽再生

**JA:** ボイスチャンネルで再生（キュー・ループ・シャッフルなど）。PLANA / ARONA 対応（同一 VC への同時接続は不可）。MALKUTH は同じ VC に入れ、Twitch 読み上げは Discord 側で音楽と重なります。PCM ミキサーは NumPy で音楽+Discord TTS を合成。YouTube は選択音声に実 URL がある抽出だけを成功とし、SABR 等で NO audio が連続したらキューを保持したまま止め、次の `/play` で再開します。YouTube の Deno / Node は V8 ヒープを 1024MB に制限し、再生停止時にプロセスツリーごと終了します。  
**EN:** Play audio in voice channels with queue, loop, shuffle, and more. PLANA / ARONA (same VC at once is not allowed). MALKUTH may share that VC; Twitch read-aloud mixes with music on Discord's side. PCM mixer uses NumPy for music+Discord TTS mix. YouTube extraction succeeds only when the selected audio format has a real URL. After consecutive NO audio failures the queue is kept and playback pauses until the next `/play`. YouTube Deno / Node heaps are capped at 1024MB and the process tree is killed when playback stops.

- YouTube / Spotify / ニコニコ動画 / その他 yt-dlp 対応ソース  
  **EN:** YouTube, Spotify, NicoNico, and other yt-dlp sources

![Music Playback](https://coffin299.github.io/ProjectMOMOKA/assets/images/playmusic.png)

*JA: ボイスチャンネルでの音楽再生 — キュー・ループ・シャッフル対応。*  
*EN: Play music in a voice channel — queue, loop, and shuffle supported.*

---

## Twitch Chat Read-aloud / Twitchチャット読み上げ

**JA:** Twitch コメント読み上げは **MALKUTH** 専用です。PLANA の Discord チャンネル読み上げ（`/say` `/speech` `/tts join`）とは別 Bot です。  
**EN:** Twitch chat read-aloud runs on **MALKUTH**. Discord channel TTS (`/say`, `/speech`, `/tts join`) stays on PLANA.

On MALKUTH, `/tts_setting user_id:<Discord ID> twitch:<URL or login>` links a Discord account to one or more Twitch channels and stores the mapping in MOMOKA's SettingsDB. Users can link themselves; linking another account requires server management permission. When a linked user is in a voice channel and one of their Twitch channels goes live, MALKUTH automatically joins that voice channel and starts reading chat with the configured Style-Bert-VITS2 model (shared with PLANA so VRAM is not doubled). Occupancy is detected from voice states so the bot does not leave just because Members Intent is off; other MOMOKA bots in the VC are not counted as humans. Twitch IRC reconnects automatically if the chat socket drops. `/tts join` starts the linked user's Twitch read-aloud manually, `/tts stop` removes one listener, `/tts leave` stops the guild session, and `/tts autojoin` shows or changes the global auto-join setting. MALKUTH may share a VC with PLANA / ARONA. TTS queues are bounded and WAV buffers close after playback; the Style-Bert-VITS2 worker is started at bot launch and stays resident to keep VRAM warm (`tts.preload_on_startup: true`, `tts.model_idle_unload_seconds: null`).

## Media Downloader / メディアダウンローダー

**JA:** 動画・音声を取得し、Cloudflare Tunnel 経由の一時リンクで共有します（約 10 分で失効）。  
**EN:** Fetch video or audio and share via a Cloudflare Tunnel temporary link (~10 min expiry).

- `/download_video` — **JA:** URL または検索語。フォーマット選択（Components V2）後に共有 · **EN:** URL or search; pick a format (Components V2), then share
- `/download_audio` — **JA:** 音声のみ（mp3 / m4a / opus / flac / wav） · **EN:** audio only (mp3 / m4a / opus / flac / wav)

![Media Downloader](https://coffin299.github.io/ProjectMOMOKA/assets/images/media_downloader.png)

*`/download_video` / `/download_audio` — JA: フォーマット選択後、Tunnel 一時リンクで共有（約 10 分で失効）。 / EN: format picker, then share via Tunnel temporary link (~10 min expiry).*

---

## Also included / その他

- **TTS** — Style-Bert-VITS2（**JA:** Discord 読み上げは PLANA、Twitch 読み上げは MALKUTH。起動時にモデルを載せて VRAM を確保。英単語は kanalizer でカタカナ化 · **EN:** Discord TTS on PLANA, Twitch read-aloud on MALKUTH; models load at startup to occupy VRAM; English words → katakana via kanalizer）
- **Link Fix** — **JA:** SNS 向け公式 embed を抑制し Fix URL で引用置換（`/linkfix`、デフォルト無効） · **EN:** suppress original social embeds and quote-replace via fixers (`/linkfix`, disabled by default)
- **JA:** 地震速報 / Twitch 通知 · **EN:** Earthquake / Twitch notifications
- **JA:** ゲーム統計（VALORANT、Rainbow Six Siege） · **EN:** Game trackers (VALORANT, Rainbow Six Siege)
- **Party LFG** — **JA:** ギルド単位の4人パーティ募集（`/party`・日曜 0:00 JST リセット・**PLANA のみ**） · **EN:** Per-guild 4-player LFG (`/party`; Sunday 00:00 JST reset; **PLANA only**)
- **Utilities** — `/help` · `/language user|guild` · `/invite` · `/updates` · `/support` · `/feedback` · `/ping` · `/latex` など
- **JA:** 5 分間隔の `[MEM]` 定期ログで RSS・子プロセス・会話/メモリ件数・ディスク容量を記録し、GUI ログは 10MB × 5 でローテーションする · **EN:** A `[MEM]` snapshot every 5 minutes records RSS, child processes, conversation/memory counts, and disk usage; GUI logs rotate at 10MB × 5
- **JA:** PLANA / ARONA / MALKUTH それぞれ `GET /health` を公開し、Discord Gateway 接続を含む稼働を UptimeRobot 等から監視できる。初回 READY で監視 URL をログ通知し、Host GUI のステータスタブでも確認できる · **EN:** Each of PLANA / ARONA / MALKUTH exposes `GET /health` so uptime monitors can watch Discord Gateway connectivity. The monitor URL is logged on first READY and shown on the Host GUI Status tab

---

## Docs & Legal / ドキュメント・法務

| | |
|---|---|
| Website | https://coffin299.github.io/ProjectMOMOKA/ |
| FAQ / Troubleshooting | https://coffin299.github.io/ProjectMOMOKA/faq/ · https://coffin299.github.io/ProjectMOMOKA/troubleshooting/ |
| Terms / Privacy | https://coffin299.github.io/ProjectMOMOKA/terms/ · https://coffin299.github.io/ProjectMOMOKA/privacy/ |
| Detailed setup (self-host) | [🇯🇵](docs/README_ja.md) · [🇺🇸](docs/README_en.md) |
| License | **AGPL-3.0** — Style-Bert-VITS2: AGPL/LGPL (`NOTICE`) |

---

<div align="center">

**MOMOKA** · [coffin299.github.io/ProjectMOMOKA](https://coffin299.github.io/ProjectMOMOKA/)

&copy; 2026 prjMOMOKA · Dev by [coffin299](https://discord.com/users/270446628622696449) &amp; [zer0latency (Autmn134F)](https://discord.com/users/583206903442571264)

</div>
