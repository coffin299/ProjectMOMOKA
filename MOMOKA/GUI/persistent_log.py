# GUI 向け永続ログ（data/ 配下 .txt / .log へ追記 + 起動時 .log 末尾復元）

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Dict, List, Tuple

from MOMOKA.services.log_sanitize import sanitize_log_message

# リポジトリルートからの data ディレクトリ
_DATA_DIR = Path(__file__).resolve().parents[2] / "data"
# 同階層の追記先（ペア）
_LOG_TXT = _DATA_DIR / "momoka_gui.txt"
_LOG_LOG = _DATA_DIR / "momoka_gui.log"
# フォーマットは QueueHandler と揃える
_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
# 起動復元の既定行数
DEFAULT_HISTORY_LINES = 10000
# 末尾読込のチャンクサイズ
_TAIL_CHUNK = 64 * 1024
# 末尾読込の最大バイト（蓄積総量に比例させない）
DEFAULT_TAIL_MAX_BYTES = 2 * 1024 * 1024
# 1 行の最大文字数
MAX_LOG_LINE_CHARS = 4000
# ローテーション: 10MB × 5
_ROTATE_MAX_BYTES = 10 * 1024 * 1024
_ROTATE_BACKUP_COUNT = 5
# 履歴キャッシュ TTL 秒
_HISTORY_CACHE_TTL_SEC = 60.0
# 履歴キャッシュの最大件数
_HISTORY_CACHE_MAX_ITEMS = 2000
# 履歴キャッシュの最大バイト概算
_HISTORY_CACHE_MAX_BYTES = 2 * 1024 * 1024
# asctime - name - LEVEL - message
_LINE_RE = re.compile(
    r"^(?P<asctime>.+?) - (?P<name>.+?) - (?P<level>[A-Z]+) - (?P<message>.*)$"
)
# 追記とマスク書換えで共有するロック（H-10）
LOG_FILE_LOCK = threading.RLock()
# 履歴パース結果の直近キャッシュ（ポーリング毎の再パース回避）
_HISTORY_CACHE_LOCK = threading.Lock()
# (path, size, mtime_ns, max_lines) → items の 1 件のみ保持
_history_cache: Tuple[Tuple[str, int, int, int], List[Dict[str, Any]]] | None = None
# キャッシュ格納時刻
_history_cache_at = 0.0


class SanitizingFormatter(logging.Formatter):
    """整形後にシークレットを伏せる Formatter。"""

    def format(self, record: logging.LogRecord) -> str:
        # 通常フォーマットする
        text = super().format(record)
        # トークン等を伏せて返す
        safe = sanitize_log_message(text, max_length=MAX_LOG_LINE_CHARS)
        # 行長上限
        if len(safe) > MAX_LOG_LINE_CHARS:
            # 末尾を切る
            safe = safe[:MAX_LOG_LINE_CHARS] + "…"
        # 返す
        return safe


class LockedRotatingFileHandler(RotatingFileHandler):
    """マスク書換えと競合しないよう共通ロックで追記する RotatingFileHandler。"""

    def emit(self, record: logging.LogRecord) -> None:
        # マスク処理と排他する
        with LOG_FILE_LOCK:
            # 通常の RotatingFileHandler 追記を行う
            super().emit(record)


def get_log_file_path() -> Path:
    """復元・追記の正本 .log パスを返す。"""
    # momoka_gui.log
    return _LOG_LOG


def attach_persistent_file_handlers(
    root_logger: logging.Logger | None = None,
) -> list[logging.Handler]:
    """momoka_gui.txt / .log へ同一内容を追記する Handler をルートへ追加する。

    .txt は既存の運用・マスク API・ドキュメントが両方を前提にしているため残す。
    正本の復元は .log のまま。
    """
    # 未指定ならルートロガー
    if root_logger is None:
        root_logger = logging.getLogger()
    # data ディレクトリを用意する
    _DATA_DIR.mkdir(parents=True, exist_ok=True)
    # 追加したハンドラ一覧
    handlers: list[logging.Handler] = []
    # 同一フォーマッタを共有する
    formatter = SanitizingFormatter(_FORMAT)
    # txt / log の両方へローテーション付きで追記する
    for path in (_LOG_TXT, _LOG_LOG):
        # 上限付きローテーション・UTF-8・共通ロック付き
        handler = LockedRotatingFileHandler(
            path,
            maxBytes=_ROTATE_MAX_BYTES,
            backupCount=_ROTATE_BACKUP_COUNT,
            encoding="utf-8",
        )
        # 伏せ字付きフォーマット
        handler.setFormatter(formatter)
        # ルートへ接続する
        root_logger.addHandler(handler)
        # 戻り値用に保持する
        handlers.append(handler)
    # 呼び出し側参照用
    return handlers


def categorize_logger_name(name: str, level: str) -> str:
    """ロガー名とレベルから GUI カテゴリを決める。"""
    # エラー優先
    if level in ("ERROR", "CRITICAL"):
        return "error"
    # stdout は一般
    if name == "stdout":
        return "general"
    # LLM
    if "MOMOKA.llm" in name:
        return "llm"
    # TTS / Music
    if "MOMOKA.tts" in name or "MOMOKA.music" in name:
        return "tts"
    # それ以外一般（GUILD_EVENT もここ）
    return "general"


def parse_log_line(line: str) -> Dict[str, Any] | None:
    """永続ログ1行を GUI 用 dict にパースする。失敗時 None。"""
    # 空行は無視
    text = line.rstrip("\r\n")
    if not text.strip():
        return None
    # 標準フォーマットを試す
    match = _LINE_RE.match(text)
    if match:
        # 名前・レベル・本文
        name = match.group("name")
        level = match.group("level")
        message = text
        # 伏せ字
        safe = sanitize_log_message(message, max_length=MAX_LOG_LINE_CHARS)
        # 返す
        return {
            "name": name,
            "level": level,
            "message": safe,
            "category": categorize_logger_name(name, level),
        }
    # パース不能でも一般 INFO として残す（復元優先）
    safe = sanitize_log_message(text, max_length=MAX_LOG_LINE_CHARS)
    return {
        "name": "restored",
        "level": "INFO",
        "message": safe,
        "category": "general",
    }


def read_log_tail_lines(
    max_lines: int = DEFAULT_HISTORY_LINES,
    path: Path | None = None,
    max_bytes: int = DEFAULT_TAIL_MAX_BYTES,
) -> List[str]:
    """ファイル末尾から最大 max_lines 行を返す（古い→新しい順）。"""
    # 正本は .log
    target = path or _LOG_LOG
    # 無ければ空
    if not target.is_file():
        return []
    # 行数上限
    limit = max(1, int(max_lines))
    # バイト上限
    byte_limit = max(1024, int(max_bytes))
    try:
        # バイナリで末尾から読む
        with target.open("rb") as fh:
            # ファイルサイズ
            fh.seek(0, 2)
            size = fh.tell()
            # 空
            if size <= 0:
                return []
            # 読む開始位置（バイト上限）
            start = max(0, size - byte_limit)
            # 開始位置へ
            fh.seek(start)
            # 上限内だけ読む
            data = fh.read(byte_limit)
            # 途中行を捨てる（ファイル先頭以外）
            if start > 0:
                nl = data.find(b"\n")
                if nl >= 0:
                    data = data[nl + 1 :]
        # デコード（壊れた文字は置換）
        text = data.decode("utf-8", errors="replace")
        # 二次コピーを避けるため deque で末尾だけ残す
        lines: deque[str] = deque(maxlen=limit)
        # 1 行ずつ
        for ln in text.splitlines():
            # 空行は捨てる
            if ln.strip():
                # 上限付きで積む
                lines.append(ln)
        # 古い→新しい
        return list(lines)
    except Exception:
        # 読込失敗は空
        return []


def load_log_history(
    max_lines: int = DEFAULT_HISTORY_LINES,
) -> List[Dict[str, Any]]:
    """起動復元用: .log 末尾をパースしたエントリ一覧。

    ファイルが前回から変わっていなければパース済み結果を再利用する。
    戻り値は共有されるため呼び出し側で変更しないこと。
    """
    # キャッシュに使うファイルの状態キー
    global _history_cache, _history_cache_at
    try:
        # サイズと更新時刻で変化を検出する（マスク書換えも検出される）
        stat = _LOG_LOG.stat()
        key: Tuple[str, int, int, int] | None = (
            str(_LOG_LOG),
            stat.st_size,
            stat.st_mtime_ns,
            int(max_lines),
        )
    except OSError:
        # ファイルが無いなどの場合はキャッシュを使わない
        key = None
    # 変化なしならキャッシュを返す
    if key is not None:
        with _HISTORY_CACHE_LOCK:
            cached = _history_cache
            cached_at = _history_cache_at
        # TTL 内かつキー一致
        if (
            cached is not None
            and cached[0] == key
            and (time.monotonic() - cached_at) <= _HISTORY_CACHE_TTL_SEC
        ):
            return cached[1]
    # 末尾行
    lines = read_log_tail_lines(max_lines=max_lines)
    # 結果
    items: List[Dict[str, Any]] = []
    # 概算バイト
    approx_bytes = 0
    # 1行ずつ
    for line in lines:
        # パース
        parsed = parse_log_line(line)
        # 成功分だけ
        if parsed is not None:
            items.append(parsed)
            # メッセージ長を加算
            approx_bytes += len(str(parsed.get("message") or ""))
    # 上限超過ならキャッシュしない
    can_cache = (
        key is not None
        and len(items) <= _HISTORY_CACHE_MAX_ITEMS
        and approx_bytes <= _HISTORY_CACHE_MAX_BYTES
    )
    # 最新結果だけを保持する（上限 1 件なので増え続けない）
    if can_cache:
        with _HISTORY_CACHE_LOCK:
            _history_cache = (key, items)
            _history_cache_at = time.monotonic()
    elif key is not None:
        # 大きすぎる結果はキャッシュを捨てる
        with _HISTORY_CACHE_LOCK:
            _history_cache = None
            _history_cache_at = 0.0
    # 返す
    return items
