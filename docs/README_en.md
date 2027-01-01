# 📚 MOMOKA Detailed Documentation (English)

> **If you only want to use the hosted bots**, start at the [website](https://coffin299.github.io/ProjectMOMOKA/) ([FAQ](https://coffin299.github.io/ProjectMOMOKA/faq/) / [Troubleshooting](https://coffin299.github.io/ProjectMOMOKA/troubleshooting/)).  
> This document is mainly for **self-hosting and developers**.  
> Listing copy: [App Directory](bot_listing_discord.md) · [top.gg](bot_listing_topgg.md) ([index](bot_listing.md))

## Table of Contents

- [Overview](#overview)
- [Main Features](#main-features)
- [Setup](#setup)
- [Configuration](#configuration)
- [Health check (UptimeRobot)](#health-check-uptimerobot)
- [Command List](#command-list)
- [Feature Details](#feature-details)
- [Troubleshooting](#troubleshooting)

---

## Overview

**MOMOKA** runs **three Discord bots in one process**: **PLANA** (primary), **ARONA** (companion), and **MALKUTH** (Twitch chat read-aloud). PLANA and ARONA each work standalone for LLM chat and music. ARONA and MALKUTH are optional; invite them from `/help` or `/invite`.

### Triple Bot

| Bot | Role | Invite |
|-----|------|--------|
| **PLANA** | Primary — LLM, music, Discord TTS, images, notifications, trackers, party LFG, Link Fix, utilities | [Invite](https://discord.com/oauth2/authorize?client_id=1031673203774464160) |
| **ARONA** | Companion — LLM, music, utilities. TTS/images/notifications/trackers/party/Link Fix redirect to PLANA | Optional via `/help` / `/invite` |
| **MALKUTH** | Twitch chat read-aloud only. May share a VC with PLANA / ARONA | Optional via `/help` / `/invite`. Create a separate Discord Application |

- Create **three Discord Applications** and enable **Message Content Intent** on PLANA and ARONA. MALKUTH mainly uses slash commands and voice
- The old root `config.yaml` / `config.default.yaml` are **not used** (no compatibility)

### Features

- 🤖 **Multi-model AI chat** — OpenAI, Google Gemini, NVIDIA NIM, OpenRouter, Numes, KoboldCPP, and more
- 🧭 **Agent router** — Auto-dispatch to conversation / coding / command
- 🎵 **Music playback** — YouTube, Spotify, NicoNico, and more (PLANA / ARONA)
- 🎨 **Image generation / Discord TTS / notifications / trackers / party LFG** — **PLANA only**
- 🔊 **Twitch chat read-aloud** — **MALKUTH only** (may share a VC with PLANA / ARONA)
- 🔗 **Link Fix** — Suppress original social embeds and quote-replace via fixer proxies (`/linkfix`, **PLANA only**)
- 🎲 **Utilities** — `/help` (🇯🇵/🇺🇸 + paging; user→guild→app→en), `/language user|guild` (UI language override), `/invite` (Components V2), `/updates` (Components V2, 5 per page), `/ping`, `/latex`, media download (`/download_video` / `/download_audio`, Components V2), and more

---

## Main Features

### 1. AI Chat (LLM)

Mention `@PLANA` or `@ARONA` to chat. **In DMs, no mention is required** — plain messages get a reply and conversation history is kept.

#### Supported Models

- **OpenAI**: GPT-4o, GPT-4 Turbo
- **Google**: Gemini family
- **NVIDIA NIM**: Kimi, Llama, DeepSeek R1, and more
- **OpenRouter**: Free Models Router (`openrouter/free`) and more (unified API)
- **Numes**: OpenAI Chat Completions-compatible marketplace (`numes/<author>/<model>`; the API receives `author/model`)
- **KoboldCPP**: Local LLM servers

#### Highlights

- Image recognition (supported models)
- Conversation history
- Web search
- **Per-user memory** — `/memory add` `/memory list` `/memory clear` and the LLM `memory` tool; only looks up another user when you ask about them with an @mention (SettingsDB `user_memories`)
- **Agent** — Classifies mode before mention / reply / /chat
- **Automatic API key rotation** on rate limits / server errors

### 2. Music Playback

PLANA and ARONA can play in voice channels (queue, loop, shuffle, etc.).
On stream failures (HTTP 403 / NO audio / YouTube bot challenges / SABR missing audio URLs, etc.), an error panel is shown and `current_track` is cleared so the next `/play` is not stuck. YouTube extraction succeeds only when the selected audio format has a real URL. When a PO Token provider is active, cookie-less yt-dlp default clients are tried first. Pipe failures retry the same track with up to 3 client/cookie combinations (`mweb` + cookies is skipped). After 3 consecutive NO audio failures, queue consumption stops and the remaining queue is kept until the next `/play` (not applied to NicoNico and other non-YouTube sources). If pipe-side yt-dlp exits first, empty FFmpeg waits are aborted and the process tree is reaped before retry.
If a long track (often 1h+) is cut mid-stream by CDN/pipe expiry, the bot does **not** treat it as queue end / VC leave: it auto-resumes the same track from the current position up to 5 times (YouTube pipe uses `--download-sections` for mid-track resume).
PLANA and ARONA **cannot share the same VC at once** (load control): if one bot is already connected, the other is refused. If both are already in the same channel, **ARONA (companion) disconnects** and PLANA stays. MALKUTH may share that VC.

The PCM mixer (`AudioMixer`) uses NumPy vectorized add/clip so music and TTS can share one VC with lower CPU cost. YouTube JS challenge solvers (Deno / Node) are capped at a 1024MB V8 heap and killed with their process tree on skip or stop, so Deno is not left running after the parent exits.

#### Sources

- YouTube / Spotify / NicoNico / other yt-dlp media

### 3. Image Generation (PLANA only)

Default provider is **Modal T4** (`provider: modal`) with Shiitake-Mix v2.0. Illustrious-XL v2.0 remains available in the model selector. The GPU shuts down about 2 seconds after each image. `provider: local` uses the on-host diffusers engine (`models/image-models/`). Forge settings remain in the config.

Requests on ARONA are redirected to PLANA.

### 4. Text-to-Speech

Integrated [Style-Bert-VITS2](https://github.com/litagin02/Style-Bert-VITS2) (vendored: `third_party/style_bert_vits2/`, wrapper: `MOMOKA/generator/tts/`). Models under `models/tts-models/`. See `NOTICE`. PLANA and MALKUTH share one synthesizer worker in the same process so VRAM is not doubled. By default the worker starts at bot launch, runs a dummy synthesis, and keeps the model resident in VRAM (`tts.preload_on_startup: true`).

English words are converted to katakana with [kanalizer](https://github.com/VOICEVOX/kanalizer) before synthesis (single letters / all-caps stay letter-by-letter). Applied in the TTS worker after the user dictionary.

**Discord TTS (PLANA):** `/say`, `/speech`, and `/tts join` (channel read-aloud). While music is playing, TTS is mixed on the same mixer.

**Twitch chat read-aloud (MALKUTH):** `/tts_setting` links a Discord user to Twitch channels. When a linked user is in VC and a linked channel is live, MALKUTH auto-joins and reads chat. Occupancy checks use `voice_states`, so the bot stays even when Members Intent is off and a human is uncached. Other MOMOKA bots in the VC are not counted as humans. The monitor loop reconnects Twitch IRC after drops. MALKUTH may share a VC with PLANA / ARONA; Discord mixes the two voice streams.

### 5. Game Trackers (PLANA only)

Rainbow Six Siege / VALORANT stats.

### 6. Notifications (PLANA only)

Earthquake alerts and Twitch stream notifications.

### 7. Link Fix (PLANA only)

When a supported SNS URL is posted, PLANA **suppresses the original Discord embed** and silently quote-replies with a fixer-proxy URL so media previews work.

- Examples: X (Twitter), Instagram, TikTok, Reddit, Threads, Bluesky, Facebook, Pixiv, YouTube, and more
- Skip with `fxignore` in the message, or wrap the URL in `<>`
- For X posts, if the guild `preferred_locale` is known, `🌐` / flag buttons switch original vs translated embeds (FxEmbed-compatible fixers only)
- `/linkfix` (Manage Server): per-guild master/site toggles, **bulk enable/disable all sites**, and fixer source/destination domains (Components V2; **disabled by default** — enable when needed)
- Config: `configs/link_fix_config.yaml`; guild overrides in `data/momoka.db` (namespace: `link_fix_settings`)
- If the fixer reply gets no embed, it is deleted and the original embed suppress is undone
- Suppressing the original embed requires **Manage Messages**

### 8. Party LFG (PLANA only)

Per-guild 4-player party recruitment (Components V2). Parties from other servers never appear in list or board views.

- `/party create` — public card with join/leave buttons (name + optional note)
- `/party modify` — current leader edits the note (empty clears it)
- `/party delete` — creator-only delete (even after leadership transfer)
- `/party list` — guild listing (ephemeral by default)
- `/party board` / `/party board-delete` — place or remove a channel board (edited on every party change)
- Cap 4; one listing per creator per guild; leadership transfers to the earliest remaining member on leave
- Every Sunday 00:00 (JST), all guilds' parties are disbanded (boards reset to empty)
- Config: `configs/party_config.yaml` (`party.database_path`, default `data/party.db`)

### 9. Utilities

Dice, server/user info, gacha, `/latex` (math PNG via matplotlib mathtext), etc. `/help` uses Components V2 with **🇯🇵/🇺🇸 language toggle and paging** (LLM / Music+Download / Link Fix / Twitch highlighted first). `/language user` pins your UI language, and `/language guild` pins the server-wide UI language to `ja` / `en` / `auto` (guild requires Manage Server). `/invite` also uses Components V2 for both bot invites. `/updates` fetches all GitHub commits and pages them 5 at a time in Components V2 (first/prev/next/last).

**UI language (Components V2 / Modal):** Resolved as `/language user` → `/language guild` → Discord client locale (app) → guild `preferred_locale` → English (music Now Playing panels are excluded). Covers `/help`, `/invite`, `/updates`, `/linkfix`, LLM waiting panels, media download, `/feedback` Modal, image-generation Modal, and related surfaces.

**Slash command descriptions:** Shown according to the Discord client language (Japanese / English / Korean / Vietnamese / Chinese Simplified & Traditional / Spanish / French / German / Portuguese / Russian / Thai / Indonesian) via `configs/commands_i18n_config.default.yaml` (loaded directly; no runtime copy). Missing translations and unsupported locales fall back to English. Command names stay in English.

#### Media download (Components V2)

Fetches media with yt-dlp and shares it via a **Cloudflare Named Tunnel** temporary link (~10 min expiry). Files are not uploaded to third-party hosts.

#### Cloudflare Tunnel (`media_share`) setup (summary)

1. Create a Named Tunnel in Zero Trust and add a Public Hostname (e.g. `downloader.momoka-project.com`)
2. Service URL: `http://127.0.0.1:8765` (run `cloudflared` on the same PC as the bot)
3. Align `public_base_url` / `port` under `external_services.media_share` in `configs/core_config.yaml`
4. Links look like `https://downloader.momoka-project.com/d/momoka-file-token-<token>`

Recommended: rate-limit `/d/*` on Cloudflare. Do not force Cloudflare Access login (shared links must stay open).

| Command | Description |
|---------|-------------|
| `/download_video <query>` | Download from a URL or search query. Shows a Components V2 format picker, then auto-merges best audio and shares |
| `/download_audio <query> <format>` | Extract audio only (mp3 / m4a / opus / flac / wav) and share |

- Format labels do **not** show “video only” notes (audio is merged after selection)
- The format picker shows the extension first and prefers mp4 over webm at the same resolution
- Unsupported URLs and unavailable formats get cause-specific guidance (tag/listing pages are not allowed)
- **Allowlist**: `configs/media_downloader_allowlist.default.json` (copied to `media_downloader_allowlist.json` on first start). Adult IEs and private IPs are rejected. Not applied to `/play`
- Share links use Cloudflare Tunnel (expire≈600s, token URLs). Entries are persisted in SettingsDB (`media_share_entries`) so links survive bot restarts until expiry. Local temp files are deleted after ~600 seconds
- For YouTube, Deno (recommended) or Node.js 22+ plus `yt-dlp[default]` is advised (same EJS guidance as music)

---

## Setup

### Requirements

- **Python 3.11.x** (required; 3.10 / 3.12+ not supported)
- **Node.js 20+** (required to build and run the bundled BgUtils PO Token Provider)
- Discord bot tokens for PLANA, ARONA, and MALKUTH
- **Message Content Intent** enabled on the PLANA and ARONA applications
- API keys as needed
- (Optional) Netscape-format `youtube_cookies.txt` in the project root

### Installation

1. **Clone**
   ```bash
   git clone https://github.com/coffin299/ProjectMOMOKA.git
   cd ProjectMOMOKA
   ```

2. **Configuration**
   - On first run, each missing `configs/<category>_config.yaml` is copied from the matching `*_config.default.yaml` (except `commands_i18n`, which is loaded directly from the default file)
   - **Public repo:** never commit runtime `configs/*_config.yaml` (tokens/API keys), `configs/media_downloader_allowlist.json` (runtime copy), `.env`, `data/*.db`, or credential files (gitignored). Defaults must keep `YOUR_*` placeholders only
   - Manual copy example:
     ```bash
     copy configs\bots_config.default.yaml configs\bots_config.yaml   # Windows
     cp configs/bots_config.default.yaml configs/bots_config.yaml     # Linux/Mac
     ```
   - **Root `config.yaml` is not read**

3. **Required edits**
   - `configs/bots_config.yaml` — `bots.plana.token` and `bots.arona.token`
   - `configs/llm_config.yaml` — API keys

4. **Invite bots**
   - [PLANA](https://discord.com/oauth2/authorize?client_id=1031673203774464160)
   - Add ARONA optionally from PLANA /help / /invite

5. **Start**

   **Windows (recommended):**
   ```bash
   startMOMOKA.bat
   ```

   **Manual:**
   ```bash
   py -3.11 -m venv .venv
   .venv\Scripts\activate  # Windows / source .venv/bin/activate  # Linux/Mac
   pip install -r requirements.txt
   python main.py
   ```
   On start, the **Tauri 2 + Svelte** host GUI (Discord dark, WebView2) opens. Sidebar: Overview / **Status** / Web / General / LLM / TTS+Music / Error / **Log management**. Overview shows Active VC (MALKUTH Twitch read-aloud is shown in green), LLM I/O summary + average latency, joined servers (name/id only), join/leave, ping/uptime. **Status** shows PLANA / ARONA / MALKUTH `/health` state and monitor URLs. Panels scroll independently. The Web tab embeds a WebView for YouTube / Niconico login and cookie export to the Host API (plus manual “YT / Nico cookie save” buttons). If embedding fails, a separate login window is opened. The WebView is hidden when not selected, and after cookie harvest it returns to `about:blank` so YouTube is not left resident (this avoids freezing the main Host GUI). Opening the Host API URL in a normal browser will not drive the Web tab — use the Host GUI from `startMOMOKA.bat`. Rebuild after `GUI_BUILD_ID` changes.  
   Log colors: `[USER_INPUT]` yellow-green, `[LLM_RESPONSE]` cyan, `[GUILD_EVENT]` blue; `[PLANA]` / `[ARONA]` / `[MALKUTH]` tag colors unchanged. `[LLM_RESPONSE]` includes `requester_id=<Discord user id>` for search.  
   API binds `127.0.0.1` only with a startup Bearer token (**not** the future guild-admin web dashboard; do not expose in a browser).  
   All logs append to `data/momoka_gui.txt` and `data/momoka_gui.log`, each rotating at **10MB × 5**. On start the GUI restores up to **10000 lines** from the `.log` tail (with a byte cap). Clear affects the UI only. The process emits a `[MEM]` snapshot every 5 minutes (RSS, child processes, conversation/memory counts, disk usage).
   **Log management** panel: search logs and DB (`speech_auto_join_users` / VC restart-session `requester_id`) by Discord user ID. Logs: mask selected/all (keep timestamp only in `.log`/`.txt`). DB: hard-delete selected/all. APIs: `GET /privacy/search`, `POST /privacy/logs/mask`, `POST /privacy/db/delete`.  
   On first run, `startMOMOKA.bat` auto-builds `gui-tauri` when the binary is missing, or when `gui-tauri/GUI_BUILD_ID` differs from the installed release stamp. It also prepends common cargo/npm PATH locations. Requires Rust, Node, and VS Build Tools; if missing, warns and continues without the GUI. `gui-tauri.exe` is gitignored, so other PCs must build locally. The Host GUI UI is served by FastAPI from `gui-tauri/build`; Tauri navigates to `http://127.0.0.1:<port>/?t=<token>` and loads metrics over HTTP `/snapshot` (EventSource for logs). Only the Web tab uses Tauri IPC. StatusBar `api` shows failures. Lifetime uses Job Object, parent PID, and an API watchdog on `/host-gui/api/ping`. HTTP fetches abort after 8 seconds. Leftover Host Tauri is stopped first. Bot still runs if the GUI build fails.  
   Code: `MOMOKA/GUI/` + `gui-tauri/`. Status **Servers** is PLANA only; **VC** combines PLANA / ARONA music sessions and MALKUTH read-aloud sessions; **LLM** combines PLANA + ARONA.

   On first run, `startMOMOKA.bat` runs `npm ci` and builds the bundled
   Provider v1.3.1. MOMOKA starts it before the bots, checks `/ping`, and
   stops the process it owns on GUI, `/shutdown`, or Ctrl+C shutdown.
   Provider and yt-dlp output is redacted and shown in the TTS+Music log.

   > **Security:** upstream v1.3.1 may bind to non-loopback interfaces.
   > Use Windows Firewall to block inbound TCP 4416 from non-local hosts.

---

## Configuration

Settings live under `configs/` as category YAML files. Each key is documented with Japanese comments in the matching `*_config.default.yaml` (runtime files are `*_config.yaml`).

| File | Purpose |
|------|---------|
| `bots_config.yaml` | PLANA/ARONA/MALKUTH tokens, invites, roles |
| `llm_config.yaml` | Models, provider API keys, personas |
| `music_config.yaml` | Volume, queue, cookie path, etc. |
| `tts_config.yaml` | TTS models (shared by PLANA Discord TTS and MALKUTH Twitch read-aloud) |
| `images_config.yaml` | Image generation (PLANA) |
| `notifications_config.yaml` | Earthquake / Twitch (PLANA) |
| `tracker_config.yaml` | Game stats (PLANA) |
| `party_config.yaml` | 4-player party LFG (PLANA; dedicated SQLite) |
| `debate_config.yaml` | debate / cross_check |
| `link_fix_config.yaml` | Link Fix (suppress + quote-replace social embeds, PLANA) |
| `count_config.yaml` | Server-count posting to bot lists (top.gg, Void Bots, DEL, etc., PLANA) |
| `utilities_config.yaml` | Utilities |
| `core_config.yaml` | Shared core settings (`presence.activity_type` / `presence.status` / `presence.status_rotation`; placeholders `{guild_count}` `{version}` `{build_date}` `{status_version}`). `memory_monitor` sets the periodic RSS log interval and optional tracemalloc |
| `health_check_config.yaml` | PLANA / ARONA / MALKUTH HTTP `/health` bind, ports, and public URL |
| `commands_i18n_config.default.yaml` | Slash command description i18n catalog (loaded directly; no runtime copy) |

### Health check (UptimeRobot)

PLANA, ARONA, and MALKUTH run in **one process**. Each bot serves an independent HTTP `/health` that reports **Discord Gateway connectivity**, not merely process liveness. Settings live in `configs/health_check_config.yaml`.

| Item | Spec |
|------|------|
| Methods | `GET` / `HEAD` |
| Path | `/health` |
| Healthy | HTTP 200 `{"status":"ok","service":"PLANA"}` |
| Unhealthy | HTTP 503 `{"status":"down","service":"PLANA"}` |
| Default bind | `0.0.0.0` |
| Default ports | PLANA `8080` / ARONA `8081` / MALKUTH `8082` |

HTTP 200 requires: initialization complete, `is_ready()`, not closed, Gateway connected, and a responsive event loop. The endpoint returns 503 before READY and while the Gateway is reconnecting. After process exit the HTTP server is gone, so external monitors see a connection failure.

```yaml
health_check:
  enabled: true
  host: 0.0.0.0
  public_host: YOUR_PUBLIC_HOST
  public_scheme: http
  plana:
    port: 8080
    public_url: ''
  arona:
    port: 8081
    public_url: ''
  malkuth:
    port: 8082
    public_url: ''
```

- `health_check.enabled: false` skips the HTTP server
- Keep ports separate via `health_check.plana.port` / `health_check.arona.port` / `health_check.malkuth.port`
- Responses never include tokens, exceptions, or host details
- Per-request access logs are omitted; Gateway connect/disconnect/reconnect, health transitions, and HTTP start/stop/bind failures are logged
- On first READY the monitor URL is written to logs. If PLANA Discord log channels are configured, the same line is delivered there as a startup notice
- The Host GUI **Status** tab shows ok/down and the URLs
- Set the public URL with `health_check.public_host` (optional `public_scheme`) or per-bot `public_url`

UptimeRobot example (5-minute interval, any non-200 is down, Discord webhook on down and recovery):

- PLANA: `http://YOUR_PUBLIC_HOST:8080/health`
- ARONA: `http://YOUR_PUBLIC_HOST:8081/health`
- MALKUTH: `http://YOUR_PUBLIC_HOST:8082/health`

Public access needs firewall/router port forwarding or a reverse proxy. Prefer HTTPS. This is separate from the Host GUI API (`127.0.0.1`).

### Runtime data (SQLite)

Per-guild / per-channel overrides are stored in `data/momoka.db` as **normalized tables**.

Examples: `channel_llm_models`, `link_fix_guilds` / `link_fix_sites`, `tts_channel_settings`, `speech_guild_settings`, `twitch_watch`, `earthquake_guild_config`, `logging_channels`, `vc_playback_sessions`. Schema version lives in `schema_meta.version` (currently 4).

If TTS / speech settings fail to load, empty in-memory state is not written back on cog unload (avoids wiping the DB). Per-guild speech settings and dictionary updates prefer `SettingsDB.save_guild()`. Full `tts_channel_settings` replaces reject non-dict input before DELETE.

#### Security boundary notes (Aug 2026 audit remediation)

- `/play`, media download, and LLM image fetches go through `url_safety` (reject non-http(s), DNS checks, peer IP verification)
- Image models accept `.safetensors` only
- Media downloads enforce filesize / duration / concurrency / disk quota / cooldown
- `allowed_channel_ids` is enforced in the LLM listener and `interaction_check` (empty = allow all). DMs use `allowed_channel_allow_dm`
- Invite OAuth permissions are minimized (View/Send/Embed/Attach/History/Connect/Speak/Voice Activity/Manage Messages)
- Host GUI log masking uses atomic file replace plus live `event_id` / `content_hash` updates. Delete-all requires a strict boolean
- Host GUI Bearer token stays in the Tauri **Rust side only** (not exposed to the frontend; API and SSE go through invoke/events)
- Host GUI waits for `/status` readiness before launching Tauri; metrics use `/snapshot`. Start/stop uses a generation lock, Windows Job Object, and parent-PID watchdog
- On Bot shutdown, console / Host GUI / persistent file logs are flushed first, then Tauri is terminated (PID tracking, orphan sweep under gui-tauri, `app.exit` when the Host API dies). Discord log-channel forwarding is detached during shutdown
- Status / VC / guilds metrics are snapshotted on the Bot event loop (not read directly from the API thread)
- Discord forwarded logs drop `[USER_INPUT]` / `[LLM_RESPONSE]`
- `channel_llm_models` / `response_time_samples` use per-bot_id / per-model UPSERT (avoids dual-bot wipe races)
- webpage GitHub Actions pin third-party actions to commit SHAs

#### Host vs. guild settings boundary

The web dashboard may change only guild-admin namespaces: earthquake, Twitch, Link Fix, speech settings, and the speech dictionary. Dashboard code must use `SettingsDB.save_guild()` or `save_guild_async()` and must never modify another guild's rows.

`logging_channels`, `log_viewer_config`, `fileio_deletion_schedule`, `media_share_entries`, `response_times`, and `user_memories` are host-only namespaces and must not be read or written through guild administration pages. Channel-scoped LLM, image-model, and TTS settings are also outside the guild-admin dashboard scope.

#### Authorization matrix (Discord / future dashboard)

| Setting | Discord permission (current) | When dashboard ships |
|---------|------------------------------|----------------------|
| Link Fix / earthquake / Twitch config | Manage Guild | Manage Guild (re-check server-side) |
| Speech dictionary / speech controls | Some member-usable today | **Align to Manage Guild before public dashboard** |
| Bot token / LLM API keys / Twitch secret | Host YAML only | **Never expose to the browser** |
| logging_channels / shutdown / admin | Bot owner only | Out of dashboard scope |

#### Host ops GUI (Tauri) vs future guild dashboard

- Host GUI API (`/host-gui/*`, `127.0.0.1`, startup Bearer token) is for the bot operator only. It is **separate** from guild settings, OAuth, and any public browser UI.
- Host GUI log delivery uses **Rust-side Bearer SSE** (token never reaches the frontend) plus `/logs/history` polling (every 30 s as a gap filler while SSE is live, every 1 s otherwise; no new request while one is pending). Live log lines are batched into the UI every 100 ms. WebSocket `/logs` remains compatibility-only (`bearer.<token>`). Message-auth WebSockets are not used
- After Bot/GUI shutdown, Tauri is not left behind: **shutdown logs are flushed and briefly drained first**, then Python sweeps tracked/orphan PIDs; Tauri also quits when the Host API becomes unreachable (Shutdown does not close the window immediately)
- The Host GUI Web tab creates the child WebView only while visible, returns it to `about:blank` after cookie harvest, and does not re-enter visibility sync. The watchdog uses `/host-gui/api/ping`
- LLM image URL fetches use `MOMOKA.utilities.url_safety` for SSRF protection (private IPs + redirect re-validation)
- The future guild-admin dashboard must use Discord OAuth + Manage Guild + `save_guild` only. Do not expose host namespaces, shutdown, tokens, or local-service proxies there.

#### Future web dashboard notes (not implemented yet)

- Authenticate with Discord OAuth2; verify guild membership and Manage Guild on the server
- Never trust client-supplied `guild_id` (IDOR). Persist only via `save_guild`
- CSRF protection and a CORS origin allowlist; never put the bot token in the browser
- Do not proxy local services (bgutil / Forge) to guild admins
- Reuse `MOMOKA.services.log_sanitize.sanitize_log_message` for access-log redaction
- Link Fix custom domains reject internal hosts and private IPs (`normalize_domain`)

#### Bot tokens (`bots_config.yaml`)

```yaml
bots:
  plana:
    token: YOUR_PLANA_BOT_TOKEN
  arona:
    token: YOUR_ARONA_BOT_TOKEN
  malkuth:
    token: YOUR_MALKUTH_BOT_TOKEN
```

#### LLM (`llm_config.yaml`)

```yaml
llm:
  model: "google/gemini-2.5-pro"
  # OpenRouter example: model: "openrouter/free"
  max_images: 5
  max_images_per_request: 8
  # Max bytes per URL/attachment image (reject before/during download if exceeded)
  max_image_bytes: 8388608  # 8 MiB default; existing llm_config.yaml is left unchanged
  providers:
    google:
      api_key1: YOUR_KEY
      api_key2: YOUR_KEY_2  # rotates on rate limit
    openrouter:
      base_url: https://openrouter.ai/api/v1
      api_key1: YOUR_OPENROUTER_KEY
      # optional (ranking / app identity)
      http_referer: https://coffin299.github.io/ProjectMOMOKA
      x_title: Project MOMOKA
    # Numes example: model: "numes/deepseek/deepseek-chat-v3.1"
    numes:
      base_url: https://api.numes.ai/api/v1
      api_key1: YOUR_NUMES_KEY
      http_referer: https://coffin299.github.io/ProjectMOMOKA
      x_title: Project MOMOKA
```

#### Images / TTS / Music

- Images: `configs/image_generator_config.yaml` — `provider: modal` (default, Illustrious-XL on a Modal T4) or `provider: local` with weights at `models/image-models/<name>/<name>.safetensors`
- TTS: `models/tts-models/` + `tts_config.yaml` (`bert_dtype: fp16` on CUDA by default; features cast back to fp32 before the acoustic model; `preload_on_startup: true` loads the model at boot)
- Music: `music_config.yaml` (`default_volume`, `max_queue_size`, `max_guilds`, cookie path, etc.)

---

## Command List

### AI Chat (LLM)

| Command | Description |
|---------|-------------|
| `@PLANA` / `@ARONA` `<message>` | Chat via mention |
| (Plain text in DM) | Chat without mention (history kept) |
| `/chat <message>` | Chat without mention (no history; no history hint in DMs) |
| `/memory add <content>` | Append a note to your personal memory |
| `/memory list` | List personal memory (Components V2 with per-row delete) |
| `/memory clear` | Clear your personal memory |
| `/clear_history` | Reset history |
| `/switch-models` | Per-channel model |
| `/hotreload_llm_apikeys_and_models` | Reload `configs/llm_config.yaml` and apply API keys / models to PLANA and ARONA without restart (bot operators only: `admin_user_ids` or `support.developer_user_id`) |

\* `debate` / `cross_check` / `feedback` are LLM tools (multi-round debate + judge / light 3-step check / developer feedback form).
\* `max_tool_iterations` (default 5) caps tool round-trips; if exceeded, the bot generates a final answer from existing tool results without further tools.
\* `tool_status` (enabled by default): when a web search starts, the text so far is flushed to Discord with a localized "🔍 Searching...." line (with the query) below it; the post-search answer continues in a new paragraph.
\* LLM replies (waiting, body, split continuations, debate posts) are sent `@silent` (suppress notifications) by default.
\* `/hotreload_llm_apikeys_and_models` applies the whole `llm_config.yaml` (API keys, models, fallbacks, router, prompts, error_msg, search settings, etc.). In-flight replies finish with the old settings; new requests use the new ones. If the YAML is broken, nothing is replaced and current settings are kept. Adding/removing `active_tools` and `concurrency` still require a restart.

### Music

| Command | Description |
|---------|-------------|
| `/play` `/pause` `/resume` `/stop` `/skip` | Playback |
| `/seek` `/volume` `/queue` `/shuffle` `/clear` `/remove` `/nowplaying` `/loop` | Queue & volume |
| `/hotreload_yt_cookies` | Reload YouTube cookies (bot operators only: `admin_user_ids` or `support.developer_user_id`) |

YouTube cookies use a project-root source file (`youtube_cookies.txt`, `youtube_cookie.txt`, or `music.youtube_cookie_file`). **On startup, any non-empty match is loaded automatically** into `data/youtube_cookies.runtime.txt` so yt-dlp write-back cannot wipe the original. After one Host GUI Web-tab login, cookies are re-exported every `music.youtube_account.reload_minutes` (default 60, min 15) via `youtube.com/robots.txt` (URL is left alone while the Web tab is visible). Manual options: “YT cookie save” or `/hotreload_yt_cookies`. If logs show `Sign in to confirm you're not a bot` or `cookies are no longer valid`, sign in again on the Web tab.

Now Playing panel (Components V2): title (##) with channel under it; progress as one inline-code line (`bar time / total`). Position is based on real PCM frames. Audio is primed before Discord `play` so startup silence does not shift the audible start by a few seconds. Pause / Skip / Stop (Confirm/Cancel) / Loop / QLoop / QShuffle (in-place queue shuffle; does not replace the Queue object). Queue list (up to 5 + paging) only when upcoming tracks exist. URL `/play` queries are kept as history on the stopped panel. When the queue ends, playback stops, or the bot disconnects, the panel keeps the same layout with the header swapped to `Queue Finished` / `Playback Stopped` / `Playback Ended`, retains the last track’s title (URL link), channel name, thumbnail, and Requested By, shows a short status in the bottom error banner code block, and greys out all controls except the `Buy me a coffee...` donation link.
Playlist fetch limit is `music.max_playlist_items` (default 10000).
The maximum number of retained guild playback states is `music.max_guilds` (default 50). When full, the oldest inactive state is evicted before a new state can be accepted.
Music messages are sent `@silent` (suppress notifications) by default.

### Image Generation (PLANA)

| Command | Description |
|---------|-------------|
| Ask `@PLANA` to generate an image | Via AI tools |

### TTS (PLANA)

| Command | Description |
|---------|-------------|
| `/say <text>` | Speak text |
| `/tts join` | Join VC and enable read-aloud for the command channel until leave (shares music mixer). Twitch read-aloud is on MALKUTH |
| `/tts leave` | Stop channel read-aloud and leave the voice channel |
| `/speech enable` `/speech disable` | Enable / disable channel read-aloud |
| `/tts volume` | TTS volume |
| `/dictionary` | Read-aloud dictionary |

### Twitch chat read-aloud (MALKUTH)

| Command | Description |
|---------|-------------|
| `/tts_setting` | Link a Discord user to Twitch channels |
| `/tts join` | Join VC and start Twitch read-aloud when linked |
| `/tts autojoin` `/tts stop` `/tts leave` `/tts status` `/tts skip` | Auto-join, stop, status, and skip |
| `/tts volume` | TTS volume |
| `/dictionary` | Read-aloud dictionary |

### Game Trackers (PLANA)

| Command | Description |
|---------|-------------|
| `/r6s` / `/valorant` | Player stats |

### Notifications (PLANA)

| Command | Description |
|---------|-------------|
| `/earthquake_*` | Earthquake alerts (`/earthquake_settings`, Japan data only) |
| `/twitch_add` `/twitch_remove` `/twitch_list` | Twitch alerts |

### Link Fix (PLANA)

| Command / action | Description |
|------------------|-------------|
| Post an SNS URL | Suppress the original embed, then silent quote-reply with a fixer URL |
| `/linkfix` | Master/site/bulk-all toggles and fixer source/destination (Components V2, Manage Server; disabled by default) |
| Include `fxignore` | Skip Link Fix for that message |

### Party LFG (PLANA)

| Command | Description |
|---------|-------------|
| `/party create` | Create a party (public card + join/leave) |
| `/party modify` | Leader edits the note |
| `/party delete` | Creator deletes their listing |
| `/party list` | Guild listing (ephemeral by default) |
| `/party board` | Place a board in this channel |
| `/party board-delete` | Remove the board only (parties remain) |

### Utilities

| Command | Description |
|---------|-------------|
| `/help` | Help (Components V2; user→guild→app→en initial language; 🇯🇵/🇺🇸 toggle + paging) |
| `/language user` | Override your UI language (`ja` / `en` / `auto`; persisted) |
| `/language guild` | Override server-wide UI language (`ja` / `en` / `auto`; Manage Server; persisted) |
| `/invite` | PLANA / ARONA / MALKUTH invites (Components V2; user→guild→app→en) |
| `/updates` | GitHub commit history (Components V2; fetch all; 5 per page; first/prev/next/last) |
| `/download_video` `/download_audio` | Media download (Components V2, Tunnel temporary share, ~10 min expiry) |
| `/ping` `/serverinfo` `/userinfo` `/avatar` | Info (`/ping` shows Gateway + Voice WebSocket) |
| `/latex <expression>` | Render LaTeX-like math as PNG (matplotlib mathtext; not full LaTeX) |
| `/roll` `/diceroll` `/check` `/gacha` `/meow` `/support` `/feedback` | Misc |

---

## Feature Details

### Agent router

Before mention, reply-to-bot, and /chat, a lightweight router classifies conversation / coding / command / unsupported. **NSFW / adult requests are routed to conversation**, not unsupported. In coding mode, a short opener stays as plain Discord text; explanations go to `article.md` and each fenced code block is attached with a language-appropriate extension. Leaked `<thought>` / `<think>` blocks are stripped before JSON parsing, and JSON embedded inside thoughts is also scanned. Google Gemma router calls use `thinking_level=minimal` to suppress thought output. On failure, all API keys for the same provider are tried before moving to `fallback_models`. After a stream connects, an empty body (e.g. Finish reason `None`) also advances to the remaining `fallback_models`.

**Language follow-up:** The router's `lang` is injected as `[RESPONSE_LANGUAGE: xx]` at both the end of the conversation system prompt and the latest user turn (helps models such as Mistral that bias toward trailing instructions). In conversation mode only, if the reply language clearly mismatches, the same model regenerates once (`llm.language_followup`). Model selection itself is unchanged.


### API key rotation

Set `api_key1`, `api_key2`, … per provider in `llm_config.yaml`. On rate limit / server error / transient network disconnect, the next key is tried automatically (main chat and Agent router). After all keys fail, or when the response body is empty, the next entry in `fallback_models` is tried. Waiting-UI estimated response times resolve both the stored `provider/model` key and the shorter API model id, so fallback models still show an estimate when enough samples exist (otherwise “Measuring...”).

### Music

Up to 10,000 queued tracks, loop modes, volume 0–200%, auto-leave when the queue finishes, auto-leave when the VC is empty. Mid-stream cuts on long tracks resume in place instead of leaving the VC. While playing, the voice channel status is synced as `NowPlaying - track title` (if a user edits it manually, the bot stops updating; requires **Set Voice Channel Status** permission; missing permission logs once at INFO then suppresses further updates).
**No shared VC:** PLANA and ARONA cannot connect to the same voice channel at once. If they already coexist, ARONA disconnects and PLANA stays. MALKUTH may share a VC with PLANA or ARONA.

**Graceful restart resilience:** On `/shutdown`, GUI shutdown, or Ctrl+C, active VC playback (position + queue) is saved to `vc_playback_sessions` in `data/momoka.db`, then restored after startup (re-join). **Resume always starts the current track from 0s** (mid-track `-ss` with yt-dlp pipe often hits NO-audio within the startup grace window). The row is deleted once playback starts successfully. Transient misses (guild/channel not cached yet, connect timeout) keep the row and leave the restore flag unset for retry. Hard kills/crashes are out of scope. LLM replies are not auto-resumed; in-flight messages are overwritten with a restart notice and users should re-mention. Support links come from `utilities_config.yaml` (`support.discord_invite_url`, `developer_user_id`, etc.).

### Image generation (PLANA)

The LLM tool call only opens a Discord settings modal. Generation starts after the user submits it. Progress (GPU boot, steps) reuses the existing progress message. Modal limits are 2048x2048 and 32 steps. Requests above 1024px use CPU offload and VAE tiling on T4, so generation takes longer. Defaults are Euler a / 24 steps / CFG 5.5.

The Starter plan includes $30 of compute per month (T4 is about $0.59/hour). Set the Modal workspace budget to $30 so overage is not charged to the card. Do not pin a region (that multiplies the rate).

One-time setup in the existing environment (do not create a venv):

```text
pip install modal
modal token set --token-id <token_id> --token-secret <token_secret>
modal deploy MOMOKA/generator/image/modal_app.py
$env:CIVITAI_TOKEN = "<Civitai API key>"
modal run MOMOKA/generator/image/modal_app.py
Remove-Item Env:CIVITAI_TOKEN
```

Modal credentials live in `configs/image_generator_config.yaml` (`modal.token_id` / `modal.token_secret`; the file is gitignored). Create a Civitai API key in account settings and temporarily set `CIVITAI_TOKEN` as above before `modal run`. The command places only missing checkpoints on the Volume using CPU. The existing Illustrious file is reused and Shiitake-Mix v2.0 (Civitai version 1570140) is added. The GPU reads those files.

For `provider: local`, place weights at `models/image-models/<name>/<name>.safetensors`.

### Earthquake alerts (PLANA)

Receives JMA-sourced alerts via [P2P Quake JSON API v2 / WebSocket](https://www.p2pquake.net/develop/json_api_v2/#/) (EEW warning code 556, quake info code 551, tsunami code 552).

- `/earthquake_settings` — channels (simple unified / detailed per-type), per-intensity filters (including unknown), tsunami on/off (Components V2; requires Manage Server)
- `/earthquake_channel` `/earthquake_remove` `/earthquake_test` — configure, remove, or test notification destinations (requires Manage Server)
- EEW displays forecast areas/intensities, origin time, and estimated main-shock arrival time; cancellation notices are delivered, while API test alerts are never sent to production channels
- Code 554 (detection-only) is not notified. Code map: 556 = EEW (warning), 551 = quake info, 552 = tsunami
- Per the P2P API, EEW (556) content/delivery quality is unguaranteed and is not recommended for official emergency-alert use ([spec](https://www.p2pquake.net/develop/json_api_v2/#/))
- Usable on any Discord server; **Japan earthquake/tsunami data only**
- Implementation responsibilities are separated into `earthquake_constants.py`, `earthquake_map.py`, `earthquake_embeds.py`, `earthquake_protocol.py`, and `earthquake_commands.py`.

### Link Fix (PLANA)

- On a matched URL, waits briefly for Discord’s official embed, **suppresses it**, then quote-replies with a fixer URL
- Replies are `@silent`; if the fixer reply gets no embed, it is deleted and the original suppress is undone
- `/linkfix` lets each guild pick fixer denominations (e.g. `fxtwitter.com` / `vxtwitter.com`) and match domains; also supports bulk enable/disable all sites (disabled by default — enable when needed)
- Suppressing the original embed requires Manage Messages

---

## Troubleshooting

### Health check returns 503 or connection fails

1. 503 is expected right after start and during Gateway reconnect; confirm it returns 200 after READY / RESUME
2. PLANA uses `8080`, ARONA uses `8081`, and MALKUTH uses `8082`. Change ports in `configs/health_check_config.yaml`
3. `health check server failed to start` in logs means bind failed (for example a port clash); the bot itself keeps running
4. After process exit the port refuses connections. Configure UptimeRobot to treat any non-200 as down

### Bot won't start

1. Check `bots.plana.token` / `bots.arona.token` / `bots.malkuth.token` in `configs/bots_config.yaml`. If `bots.malkuth` is missing, copy the block from `bots_config.default.yaml`
2. Confirm Python 3.11.x
3. Confirm dependencies are installed
4. A root `config.yaml` alone will not work — use `configs/`

### AI doesn't respond

1. Check API keys in `configs/llm_config.yaml`
2. Enable **Message Content Intent** on the PLANA and ARONA applications
3. Confirm the selected model is available


### Music won't play

1. **DAVE (required since 2026-03-02):** Discord enforces A/V E2EE (DAVE) on non-stage VCs. Use `discord.py>=2.7` and `davey>=0.1.6,<0.2.0`. If `dave_ready=False` persists, reinstall requirements via `startMOMOKA.bat` and confirm the runtime picked up the newer davey. davey 0.2.x has breaking API changes not yet compatible with discord.py 2.7.x.
2. Check the VC connection, FFmpeg, and `youtube_cookies.txt`
3. Confirm `BgUtils PO Token Provider v1.3.1 is ready` in the GUI TTS+Music log
4. Confirm `http://127.0.0.1:4416/ping` reports version `1.3.1`
5. If the Provider build is missing, install Node.js 20+ and rerun `startMOMOKA.bat`
6. If `tv client ... DRM protected` appears, confirm the current MOMOKA-managed yt-dlp process is being used
7. If tracks skip about every 2 seconds after `missing a URL` / SABR warnings, check TTS+Music logs for `audio_url=` and `yt-dlp extract attempts:`. A queue paused after consecutive failures resumes with `/play`
8. `Voice WS timeout; reconnecting in …` (WARN) is a transient discord.py voice WS disconnect with auto-reconnect; ignore if playback resumes. If it loops, check the network
9. Ensure the bot is not server-muted and has Speak permission (server deafen alone should not block playback)
10. If `Playback error: name 'stream_url' is not defined` appears, confirm `MusicAudioSource` init checks the constructor `source` argument for a local cache file

### Twitch chat read-aloud does not start or stops immediately

1. Invite **MALKUTH** and run `/tts_setting` on MALKUTH (PLANA no longer has this command)
2. Confirm the linked user is in VC and the channel is live (`/tts autojoin` OFF disables auto-join)
3. Check `/tts status` for the session and queue size
4. Look for `Twitch IRC` / `Could not query Twitch live status` in logs. IRC reconnects automatically after drops
5. After a bot restart, a live linked user still in VC should be rejoined within about 15 seconds
6. If `bots.malkuth.token` is still a placeholder, the whole process will not start

### Image generation fails

1. Use PLANA (ARONA only redirects)
2. Check model paths and images/LLM image settings

### Earthquake alerts missing

1. `/earthquake_status` on PLANA
2. Check notification channel and WebSocket connection

---

## Support

- Discord: [https://discord.com/invite/H79HKKqx3s](https://discord.com/invite/H79HKKqx3s)
- `/support` command
- `/feedback` — submit bug reports / feature requests via Modal to developer channels (also available from LLM chat)

### Feedback setup (self-host)

Set one or more destination channel IDs under `feedback.channel_ids` in `configs/utilities_config.yaml` (the bot must be in that guild). If empty, `/feedback` and the LLM `feedback` tool cannot deliver reports. Support invite / developer profile links used in restart notices live under `support.discord_invite_url`, `developer_user_id`, and `developer_display_name` in the same file.

### License

- This project: **AGPL-3.0**
- Style-Bert-VITS2 integration: AGPL-3.0 / LGPL-3.0 (see `NOTICE`)

---

**Made by [coffin299](https://discord.com/users/270446628622696449) & [zer0latency](https://discord.com/users/583206903442571264)**

&copy; 2026 MOMOKA
