# メモリリーク再発検知用の定期計測とイベントマーカー。
from __future__ import annotations

import asyncio
import gc
import logging
import os
import sys
import threading
import time
import tracemalloc
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger("MOMOKA.memory_monitor")

# プロジェクトルート（このファイルから 2 つ上）
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
# 直近イベントを RSS 跳ね上げ時に併記するためのリングバッファ
_RECENT_EVENTS: Deque[Tuple[float, str]] = deque(maxlen=32)
# 登録済み Bot（plana / arona）
_BOTS: List[Any] = []
# 前回計測の RSS（バイト）。初回は None
_LAST_RSS_BYTES: Optional[int] = None
# 定期タスク本体
_MONITOR_TASK: Optional[asyncio.Task] = None
# tracemalloc の前回スナップショット
_LAST_TRACE_SNAPSHOT: Optional[Any] = None
# 設定スナップショット
_MONITOR_CONFIG: Dict[str, Any] = {}
# RSS 跳ね上げ判定（バイト）
_RSS_SPIKE_BYTES = 50 * 1024 * 1024
# 子プロセス分類に使うコマンドライン断片
_CHILD_KINDS = (
    ("ffmpeg", "ffmpeg"),
    ("yt-dlp", "yt-dlp"),
    ("yt_dlp", "yt-dlp"),
    ("deno", "deno"),
    ("node", "node"),
    ("tts", "tts"),
    ("worker", "tts"),
)


def record_event(name: str, **details: Any) -> None:
    """直近イベント名を記録する（RSS 跳ね上げ時の犯人特定用）。"""
    # 詳細があれば名前に連結する
    extra = ""
    # 詳細辞書が空でなければ短縮して付ける
    if details:
        # キー=値を空白区切りにする
        extra = " " + " ".join(f"{key}={value}" for key, value in details.items())
    # 現在時刻とイベント文字列を残す
    _RECENT_EVENTS.append((time.time(), f"{name}{extra}"))


def register_bot(bot: Any) -> None:
    """計測対象 Bot を登録する。"""
    # 同一インスタンスの二重登録を避ける
    if bot not in _BOTS:
        # リストへ追加する
        _BOTS.append(bot)


def _rss_bytes() -> int:
    """現プロセスの RSS を返す。取得失敗時は 0。"""
    try:
        # psutil があれば正確な RSS を使う
        import psutil

        # 自プロセスのメモリ情報
        return int(psutil.Process(os.getpid()).memory_info().rss)
    except Exception:
        # psutil 無しでも起動は続ける
        return 0


def _handle_count() -> int:
    """ハンドル数。取得できない環境では -1。"""
    try:
        # psutil のハンドル数 API
        import psutil

        # Windows は num_handles、POSIX は num_fds
        proc = psutil.Process(os.getpid())
        # Windows 優先
        if hasattr(proc, "num_handles"):
            # ハンドル数を返す
            return int(proc.num_handles())
        # POSIX のファイル記述子数
        if hasattr(proc, "num_fds"):
            # FD 数を返す
            return int(proc.num_fds())
    except Exception:
        # 取得失敗
        return -1
    # どちらも無い
    return -1


def _classify_cmdline(cmdline: str) -> str:
    """コマンドラインから子プロセス種別を返す。"""
    # 小文字化して部分一致する
    lowered = cmdline.lower()
    # 既知種別を順に照合する
    for needle, kind in _CHILD_KINDS:
        # 含まれていればその種別
        if needle in lowered:
            # 分類結果
            return kind
    # どれにも当たらなければ other
    return "other"


def _child_census() -> Dict[str, Any]:
    """子孫プロセスを種別ごとに数え、RSS 合計を返す。"""
    # 種別ごとの件数
    counts: Dict[str, int] = {
        "ffmpeg": 0,
        "yt-dlp": 0,
        "deno": 0,
        "node": 0,
        "tts": 0,
        "other": 0,
    }
    # 子孫 RSS 合計
    rss_total = 0
    try:
        # psutil で子孫を列挙する
        import psutil

        # 自プロセス
        parent = psutil.Process(os.getpid())
        # 再帰的に子孫を取る
        children = parent.children(recursive=True)
        # 各子孫を分類する
        for child in children:
            try:
                # コマンドラインを結合する
                cmd = " ".join(child.cmdline() or [])
                # 名前も補助情報にする
                name = child.name() or ""
                # 分類キー
                kind = _classify_cmdline(f"{name} {cmd}")
                # 件数を加算する
                counts[kind] = counts.get(kind, 0) + 1
                # RSS を加算する
                rss_total += int(child.memory_info().rss)
            except (psutil.Error, OSError):
                # 消えたプロセスは無視する
                continue
    except Exception:
        # psutil 失敗時は空の census
        pass
    # 件数と RSS を返す
    return {"counts": counts, "rss_bytes": rss_total}


def _dir_usage(path: Path) -> Tuple[int, int]:
    """ディレクトリの総バイト数とファイル数を返す。"""
    # 合計バイト
    total_bytes = 0
    # ファイル数
    file_count = 0
    # 無ければ 0
    if not path.exists():
        # 未作成
        return 0, 0
    try:
        # ファイルなら単体
        if path.is_file():
            # サイズと 1 件
            return int(path.stat().st_size), 1
        # 配下を走査する
        for root, _dirs, files in os.walk(path):
            # 各ファイル
            for name in files:
                # フルパス
                file_path = Path(root) / name
                try:
                    # サイズ加算
                    total_bytes += int(file_path.stat().st_size)
                    # 件数加算
                    file_count += 1
                except OSError:
                    # 消えたファイルは飛ばす
                    continue
    except OSError:
        # 走査失敗
        return total_bytes, file_count
    # 集計結果
    return total_bytes, file_count


def _matplotlib_fignums() -> int:
    """matplotlib の生存 figure 数。未 import なら -1。"""
    # 既に読み込まれているか
    pyplot = sys.modules.get("matplotlib.pyplot")
    # 未 import
    if pyplot is None:
        # 区別用
        return -1
    try:
        # 生存 figure 番号
        return len(pyplot.get_fignums())
    except Exception:
        # 取得失敗
        return -1


def _view_counts(bot: Any) -> Dict[str, int]:
    """Bot が保持する View を型別に数える。"""
    # 型名 → 件数
    counts: Dict[str, int] = {}
    # discord.py の ViewStore を辿る
    store = getattr(getattr(bot, "_connection", None), "_view_store", None)
    # 取れなければ空
    if store is None:
        # 取得不能
        return counts
    # 内部辞書候補
    views = getattr(store, "_views", None)
    # dict 以外は諦める
    if not isinstance(views, dict):
        # 取得不能
        return counts
    # message_id → {item_id: View} 形式を想定
    for item in views.values():
        # ネスト dict
        if isinstance(item, dict):
            # 各 View
            for view in item.values():
                # 型名
                name = type(view).__name__
                # 加算
                counts[name] = counts.get(name, 0) + 1
        else:
            # 単体 View
            name = type(item).__name__
            # 加算
            counts[name] = counts.get(name, 0) + 1
    # 型別件数
    return counts


def _history_stats(llm_cog: Any) -> Tuple[int, int, int]:
    """会話ギルド数・スレッド総数・本文総文字数。"""
    # 履歴辞書
    threads = getattr(llm_cog, "conversation_threads", None) or {}
    # ギルド数
    guild_count = len(threads)
    # スレッド数
    thread_count = 0
    # 本文文字数
    char_count = 0
    # ギルドごと
    for guild_threads in threads.values():
        # dict 以外は飛ばす
        if not isinstance(guild_threads, dict):
            # 次へ
            continue
        # スレッド加算
        thread_count += len(guild_threads)
        # 各スレッド
        for entries in guild_threads.values():
            # リスト以外は飛ばす
            if not isinstance(entries, list):
                # 次へ
                continue
            # 各ターン
            for entry in entries:
                # dict 以外は飛ばす
                if not isinstance(entry, dict):
                    # 次へ
                    continue
                # content
                content = entry.get("content")
                # 文字列
                if isinstance(content, str):
                    # 文字数加算
                    char_count += len(content)
                # パーツ配列
                elif isinstance(content, list):
                    # 各パーツ
                    for part in content:
                        # text パーツ
                        if isinstance(part, dict) and part.get("type") == "text":
                            # 文字数加算
                            char_count += len(str(part.get("text") or ""))
    # 集計
    return guild_count, thread_count, char_count


def _memory_stats(memory_manager: Any) -> Tuple[int, int, int]:
    """ユーザーメモリのユーザー数・総件数・総文字数。"""
    # マネージャ無し
    if memory_manager is None:
        # 0
        return 0, 0, 0
    # キャッシュ
    memories = getattr(memory_manager, "memories", None) or {}
    # ユーザー数
    users = len(memories)
    # 件数
    entries = 0
    # 文字数
    chars = 0
    # ユーザーごと
    for notes in memories.values():
        # リスト以外
        if not isinstance(notes, list):
            # 次へ
            continue
        # 件数
        entries += len(notes)
        # 各メモ
        for note in notes:
            # 文字数
            chars += len(str(note))
    # 集計
    return users, entries, chars


def _mixer_tts_sources(bot: Any) -> int:
    """全ギルド合計のミキサー tts_ ソース数。"""
    # 音楽 Cog
    music_cog = None
    try:
        # 名前で取得
        music_cog = bot.get_cog("music_cog") or bot.get_cog("MusicCog")
    except Exception:
        # Cog 未ロード
        return 0
    # 無し
    if music_cog is None:
        # 0
        return 0
    # 合計
    total = 0
    # ギルド状態
    states = getattr(music_cog, "guild_states", None) or {}
    # 各ギルド
    for state in states.values():
        # ミキサー
        mixer = getattr(state, "mixer", None)
        # 無し
        if mixer is None:
            # 次へ
            continue
        # ソース辞書
        sources = getattr(mixer, "sources", None) or {}
        # tts_ 接頭辞を数える
        total += sum(1 for name in sources if str(name).startswith("tts_"))
    # 合計
    return total


def _discord_log_queue_stats() -> Tuple[int, int]:
    """Discord ログキューの qsize とドロップ累計。"""
    # ルートロガーのハンドラ
    root = logging.getLogger()
    # 合計
    qsize = 0
    # ドロップ
    dropped = 0
    # 各ハンドラ
    for handler in list(root.handlers):
        # DiscordLogHandler だけ
        if handler.__class__.__name__ != "DiscordLogHandler":
            # 次へ
            continue
        # キュー
        queue_obj = getattr(handler, "queue", None)
        # qsize
        if queue_obj is not None and hasattr(queue_obj, "qsize"):
            try:
                # 加算
                qsize += int(queue_obj.qsize())
            except Exception:
                # 取得失敗
                pass
        # ドロップ累計
        dropped += int(getattr(handler, "dropped_count", 0) or 0)
    # 集計
    return qsize, dropped


def _image_queue_size(bot: Any) -> int:
    """画像生成キュー件数。"""
    try:
        # LLM Cog
        llm_cog = bot.get_cog("llm_cog") or bot.get_cog("LLMCog")
    except Exception:
        # 未ロード
        return 0
    # 無し
    if llm_cog is None:
        # 0
        return 0
    # 画像生成プラグイン
    generator = getattr(llm_cog, "image_generator", None)
    # 無し
    if generator is None:
        # 0
        return 0
    # キュー
    queue_obj = getattr(generator, "generation_queue", None)
    # 長さ
    return len(queue_obj) if queue_obj is not None else 0


def collect_snapshot() -> Dict[str, Any]:
    """定期ログ用の計測スナップショットを集める。"""
    # プロセス RSS
    rss = _rss_bytes()
    # asyncio タスク数
    try:
        # 実行中ループの全タスク
        task_count = len(asyncio.all_tasks())
    except Exception:
        # ループ外
        task_count = -1
    # Bot ごとの統計
    bots_info: List[Dict[str, Any]] = []
    # ミキサー TTS 合計
    tts_sources = 0
    # 画像キュー合計
    image_queues = 0
    # 登録 Bot
    for bot in list(_BOTS):
        # 表示名
        bot_id = getattr(bot, "bot_id", "?")
        # LLM Cog
        llm_cog = None
        try:
            # 取得
            llm_cog = bot.get_cog("llm_cog") or bot.get_cog("LLMCog")
        except Exception:
            # 未ロード
            llm_cog = None
        # 履歴
        guilds, threads, chars = (0, 0, 0)
        # 応答追跡
        active_responses = 0
        # クライアント数
        llm_clients = 0
        # メモリ
        mem_users, mem_entries, mem_chars = (0, 0, 0)
        # Cog があれば集計
        if llm_cog is not None:
            # 会話履歴
            guilds, threads, chars = _history_stats(llm_cog)
            # 追跡辞書
            active_responses = len(getattr(llm_cog, "_active_response_messages", {}) or {})
            # クライアント
            llm_clients = len(getattr(llm_cog, "llm_clients", {}) or {})
            # ユーザーメモリ
            mem_users, mem_entries, mem_chars = _memory_stats(
                getattr(llm_cog, "memory_manager", None)
            )
        # TTS ソース
        tts_sources += _mixer_tts_sources(bot)
        # 画像キュー
        image_queues += _image_queue_size(bot)
        # Bot 単位
        bots_info.append(
            {
                "id": bot_id,
                "hist_guilds": guilds,
                "hist_threads": threads,
                "hist_chars": chars,
                "active_resp": active_responses,
                "llm_clients": llm_clients,
                "mem_users": mem_users,
                "mem_entries": mem_entries,
                "mem_chars": mem_chars,
                "views": _view_counts(bot),
            }
        )
    # Discord ログキュー
    log_qsize, log_dropped = _discord_log_queue_stats()
    # ディスク
    cache_bytes, cache_files = _dir_usage(_PROJECT_ROOT / "cache")
    # 一時 DL
    dl_bytes, dl_files = _dir_usage(_PROJECT_ROOT / "temp_media_download")
    # 一時共有
    share_bytes, share_files = _dir_usage(_PROJECT_ROOT / "temp_media_share")
    # GUI ログ
    gui_log_bytes, gui_log_files = _dir_usage(_PROJECT_ROOT / "data")
    # スナップショット
    return {
        "rss": rss,
        "handles": _handle_count(),
        "tasks": task_count,
        "threads": threading.active_count(),
        "children": _child_census(),
        "bots": bots_info,
        "tts_sources": tts_sources,
        "log_qsize": log_qsize,
        "log_dropped": log_dropped,
        "image_queues": image_queues,
        "mpl_figs": _matplotlib_fignums(),
        "disk_cache": (cache_bytes, cache_files),
        "disk_download": (dl_bytes, dl_files),
        "disk_share": (share_bytes, share_files),
        "disk_gui": (gui_log_bytes, gui_log_files),
    }


def format_snapshot_line(snapshot: Dict[str, Any]) -> str:
    """スナップショットを 1 行ログへ整形する。"""
    # 子プロセス
    children = snapshot.get("children") or {}
    # 件数
    counts = children.get("counts") or {}
    # Bot 部分
    bot_parts = []
    # 各 Bot
    for bot in snapshot.get("bots") or []:
        # View 合計
        views = bot.get("views") or {}
        # 型別を短縮
        view_txt = ",".join(f"{name}:{count}" for name, count in sorted(views.items())) or "-"
        # 1 Bot 分
        bot_parts.append(
            f"{bot.get('id')}[g={bot.get('hist_guilds')} th={bot.get('hist_threads')} "
            f"ch={bot.get('hist_chars')} act={bot.get('active_resp')} "
            f"cli={bot.get('llm_clients')} mem={bot.get('mem_users')}/"
            f"{bot.get('mem_entries')}/{bot.get('mem_chars')} views={view_txt}]"
        )
    # ディスク
    cache_b, cache_n = snapshot.get("disk_cache") or (0, 0)
    # DL
    dl_b, dl_n = snapshot.get("disk_download") or (0, 0)
    # 共有
    sh_b, sh_n = snapshot.get("disk_share") or (0, 0)
    # GUI
    gui_b, gui_n = snapshot.get("disk_gui") or (0, 0)
    # 1 行
    return (
        f"[MEM] rss={snapshot.get('rss')} handles={snapshot.get('handles')} "
        f"tasks={snapshot.get('tasks')} threads={snapshot.get('threads')} "
        f"child_ffmpeg={counts.get('ffmpeg', 0)} child_ytdlp={counts.get('yt-dlp', 0)} "
        f"child_deno={counts.get('deno', 0)} child_node={counts.get('node', 0)} "
        f"child_tts={counts.get('tts', 0)} child_other={counts.get('other', 0)} "
        f"child_rss={children.get('rss_bytes', 0)} "
        f"tts_src={snapshot.get('tts_sources')} log_q={snapshot.get('log_qsize')} "
        f"log_drop={snapshot.get('log_dropped')} img_q={snapshot.get('image_queues')} "
        f"mpl={snapshot.get('mpl_figs')} "
        f"disk_cache={cache_b}/{cache_n} disk_dl={dl_b}/{dl_n} "
        f"disk_share={sh_b}/{sh_n} disk_gui={gui_b}/{gui_n} "
        f"{' '.join(bot_parts)}"
    )


def _maybe_log_tracemalloc(rss: int) -> None:
    """tracemalloc 有効時、RSS 閾値超過で差分上位を出す。

    注意: tracemalloc は Python ヒープのみ追跡する。
    PIL / numpy / torch などのネイティブ確保は追跡できない。
    """
    # 未開始なら何もしない
    if not tracemalloc.is_tracing():
        # 無効
        return
    # 閾値（設定、既定 512MiB）
    threshold = int(_MONITOR_CONFIG.get("tracemalloc_rss_threshold_bytes") or (512 * 1024 * 1024))
    # 未満なら出さない
    if rss < threshold:
        # まだ余裕
        return
    # 現在スナップショット
    snapshot = tracemalloc.take_snapshot()
    # 前回参照
    global _LAST_TRACE_SNAPSHOT
    # 前回があれば差分
    if _LAST_TRACE_SNAPSHOT is not None:
        # 上位 8 件
        stats = snapshot.compare_to(_LAST_TRACE_SNAPSHOT, "lineno")[:8]
        # 各行
        for stat in stats:
            # ファイル:行 と差分
            logger.info("[MEM] tracemalloc %s", stat)
    # 今回を保存
    _LAST_TRACE_SNAPSHOT = snapshot


def log_image_processing(
    *,
    image_count: int,
    source_bytes: int,
    base64_chars: int,
    chain_depth: int,
    rss_before: int,
    rss_after: int,
) -> None:
    """LLM 画像処理のイベントマーカーを出す。"""
    # 定期ログと同じロガーへ 1 行
    logger.info(
        "[MEM] llm_image count=%s src_bytes=%s b64_chars=%s chain_depth=%s "
        "rss_before=%s rss_after=%s",
        image_count,
        source_bytes,
        base64_chars,
        chain_depth,
        rss_before,
        rss_after,
    )
    # 直近イベントにも残す
    record_event(
        "llm_image",
        count=image_count,
        src_bytes=source_bytes,
        chain_depth=chain_depth,
    )


async def _monitor_loop(interval_seconds: float) -> None:
    """指定間隔で 1 行の定期ログを出す。"""
    # 前回 RSS
    global _LAST_RSS_BYTES
    # 永続ループ
    while True:
        try:
            # スナップショット
            snapshot = collect_snapshot()
            # 1 行ログ
            logger.info("%s", format_snapshot_line(snapshot))
            # 今回 RSS
            rss = int(snapshot.get("rss") or 0)
            # 跳ね上げ判定
            if _LAST_RSS_BYTES is not None and rss - _LAST_RSS_BYTES >= _RSS_SPIKE_BYTES:
                # 直近イベント
                recent = [name for _ts, name in list(_RECENT_EVENTS)[-8:]]
                # 犯人候補を併記
                logger.warning(
                    "[MEM] rss_spike delta=%s recent_events=%s",
                    rss - _LAST_RSS_BYTES,
                    recent or ["(none)"],
                )
            # 前回値を更新
            _LAST_RSS_BYTES = rss
            # tracemalloc 差分
            _maybe_log_tracemalloc(rss)
            # ついでに軽い GC 統計は出さない（オーバーヘッド回避）
            _ = gc.get_count()
        except asyncio.CancelledError:
            # 停止
            raise
        except Exception as exc:
            # 計測失敗でもループは続ける
            logger.warning("[MEM] snapshot failed: %s", exc)
        # 次周期まで待つ
        await asyncio.sleep(interval_seconds)


def start_memory_monitor(config: Optional[Dict[str, Any]] = None) -> None:
    """定期計測タスクを開始する。既に動いていれば何もしない。"""
    # 設定を保持
    global _MONITOR_CONFIG, _MONITOR_TASK
    # 呼び出し側設定
    _MONITOR_CONFIG = dict(config or {})
    # 間隔（5〜10 分、既定 5 分）
    interval = float(_MONITOR_CONFIG.get("interval_seconds") or 300)
    # 下限 60 秒（テスト以外で短くしすぎない）
    interval = max(60.0, interval)
    # tracemalloc は設定で明示されたときだけ
    if bool(_MONITOR_CONFIG.get("tracemalloc_enabled")):
        # 既に動いていなければ開始
        if not tracemalloc.is_tracing():
            # フレーム数は控えめ
            tracemalloc.start(10)
            # 有効化を残す
            logger.info("[MEM] tracemalloc enabled (native PIL/numpy/torch allocs are not tracked)")
    # 既存タスク
    if _MONITOR_TASK is not None and not _MONITOR_TASK.done():
        # 二重起動しない
        return
    # ループ上で開始
    loop = asyncio.get_running_loop()
    # タスク化
    _MONITOR_TASK = loop.create_task(_monitor_loop(interval), name="memory-monitor")
    # 起動ログ
    logger.info("[MEM] periodic monitor started interval=%ss", int(interval))


def current_rss_bytes() -> int:
    """画像処理マーカー用に現在 RSS を返す。"""
    # 内部ヘルパへ委譲
    return _rss_bytes()
