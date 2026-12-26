# MOMOKA/music/ytdlp_wrapper.py
from __future__ import annotations

import asyncio
import random
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

import logging
import yt_dlp
# yt-dlpの出力ログをMOMOKAのログシステムに統合するためのロガーを設定する
logger = logging.getLogger("MOMOKA.music.plugins.ytdlp")
from yt_dlp.utils import DownloadError, ExtractorError  # 抽出・ダウンロード失敗を個別に捕捉する

from MOMOKA.music.plugins.process_tree import install_ytdlp_popen_guard
from MOMOKA.utilities.ytdlp_job import YtdlpAbortFlag, attach_abort_hook, run_ytdlp_job
from MOMOKA.utilities.url_safety import (
    UnsafeURLError,
    assert_info_urls_safe,
    assert_safe_http_url,
    assert_user_media_query_safe,
    has_explicit_uri_scheme,
)

# 抽出プロセスが起動する JS ランタイムもジョブで回収する
install_ytdlp_popen_guard()
# 音楽抽出の同時実行上限
_EXTRACT_CONCURRENCY = 3
# 抽出セマフォ（ループごとに遅延生成）
_extract_semaphore: Optional[asyncio.Semaphore] = None
# 抽出全体デッドライン秒
_EXTRACT_DEADLINE_SEC = 90.0
# ストリーム再解決デッドライン秒
_ENSURE_STREAM_DEADLINE_SEC = 45.0


def _get_extract_semaphore() -> asyncio.Semaphore:
    """抽出用グローバルセマフォを返す。"""
    # 遅延生成
    global _extract_semaphore
    # 未作成なら作る
    if _extract_semaphore is None:
        # 2〜3 件の上限
        _extract_semaphore = asyncio.Semaphore(_EXTRACT_CONCURRENCY)
    # 返す
    return _extract_semaphore


class UnsupportedMediaError(RuntimeError):
    """DRM / 非対応サイトなど、再試行しても取得できないメディア向け例外。"""


# リポジトリルート（cwd に依存せず cookie 等を解決する）
# MOMOKA/music/plugins/ytdlp_wrapper.py → parents[3]
_REPO_ROOT = Path(__file__).resolve().parents[3]

# Trackクラス定義
@dataclass
class Track:
    # 音源または動画の元のURL
    url: str
    # 楽曲のタイトル
    title: str
    # 楽曲の長さ（秒単位）
    duration: int
    # サムネイル画像のURL（無い場合はNone）
    thumbnail: Optional[str] = None
    # 再生用の一時ストリームURL（無い場合はNone）
    stream_url: Optional[str] = None
    # リクエストを送信したユーザーのID（無い場合はNone）
    requester_id: Optional[int] = None
    # ユーザーが入力した元の検索クエリ（無い場合はNone）
    original_query: Optional[str] = None
    # アップローダーまたはチャンネル名（無い場合はNone）
    uploader: Optional[str] = None
    # アップローダー／チャンネルページのURL（無い場合はNone）
    uploader_url: Optional[str] = None
    # 音声の取得に必要なHTTPヘッダー情報（User-Agentなど、無い場合はNone）
    http_headers: Optional[dict] = None
    # 抽出成功時の format 指定（パイプ再生 CLI へ引き継ぐ、無い場合はNone）
    pipe_format: Optional[str] = None
    # 抽出成功時の player_client 列（パイプ再生 CLI へ引き継ぐ、無い場合はNone）
    pipe_player_clients: Optional[list] = None
    # 抽出成功時にクッキーを使ったか（パイプ再生 CLI へ引き継ぐ、None は自動判定）
    pipe_use_cookies: Optional[bool] = None


# --- yt-dlp 設定 ---
CACHE_DIR = Path("./cache")
CACHE_DIR.mkdir(parents=True, exist_ok=True)
# ニコニコキャッシュの参照カウント（再生中・キュー残を消さない）
_NICO_CACHE_REFS: dict[str, int] = {}
# キャッシュ総容量の上限（バイト）
_NICO_CACHE_MAX_BYTES = 512 * 1024 * 1024

# yt-dlp 本体が使う既定キャッシュ候補（OS 差を吸収）
_YTDLP_DEFAULT_CACHE_CANDIDATES = (
    Path.home() / ".cache" / "yt-dlp",
    Path.home() / "AppData" / "Local" / "yt-dlp" / "Cache",
)


def clear_ytdlp_cache() -> int:
    """起動時用: プロジェクト cache と yt-dlp 既定キャッシュを削除する。

    Returns:
        削除に成功したエントリ数（ファイル／ディレクトリ単位の概算）。
    """
    # 削除成功数を初期化する
    cleared = 0

    def _purge_path(target: Path) -> int:
        # 対象パスが無ければ何もしない
        if not target.exists():
            # 削除件数 0
            return 0
        # この呼び出しでの削除件数
        local_cleared = 0
        # ディレクトリなら中身を消す（ディレクトリ自体は残す場合もある）
        if target.is_dir():
            # 子エントリを走査する
            for child in list(target.iterdir()):
                try:
                    # ファイル／シンボリックリンクを削除する
                    if child.is_file() or child.is_symlink():
                        # ファイルを消す
                        child.unlink(missing_ok=True)
                    else:
                        # サブディレクトリを再帰削除する
                        shutil.rmtree(child, ignore_errors=False)
                    # 成功件数を加算する
                    local_cleared += 1
                except Exception as e:
                    # 個別失敗は警告に留め、他の削除は続行する
                    logger.warning("Failed to remove cache entry %s: %s", child, e)
        elif target.is_file() or target.is_symlink():
            try:
                # 単一ファイルを削除する
                target.unlink(missing_ok=True)
                # 成功件数を加算する
                local_cleared += 1
            except Exception as e:
                # 削除失敗を警告する
                logger.warning("Failed to remove cache file %s: %s", target, e)
        # このパスでの削除件数を返す
        return local_cleared

    # プロジェクトの ./cache を空にする
    cleared += _purge_path(CACHE_DIR)
    # 空ディレクトリとして再作成する
    CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # yt-dlp 既定キャッシュ候補も消す
    for cache_path in _YTDLP_DEFAULT_CACHE_CANDIDATES:
        # 存在する候補だけ対象にする
        if not cache_path.exists():
            # 次の候補へ
            continue
        try:
            # ディレクトリごと削除する（次回 yt-dlp が再作成する）
            shutil.rmtree(cache_path)
            # ディレクトリ 1 件として数える
            cleared += 1
            # 削除成功をログする
            logger.info("Removed yt-dlp cache directory: %s", cache_path)
        except Exception as e:
            # 失敗は警告に留める
            logger.warning("Failed to remove yt-dlp cache directory %s: %s", cache_path, e)

    # 結果をログする
    logger.info("yt-dlp cache cleanup finished (removed ~%s entries)", cleared)
    # 削除件数を返す
    return cleared


# cwd に依存しない。GUI の Web タブも同じファイルへ書く。
NICO_COOKIE_PATH = _REPO_ROOT / "nico_cookies.txt"
# ニコニコ動画用クッキーファイルが存在しない場合は作成する
if not NICO_COOKIE_PATH.exists():
    # 空ファイルを作成する
    NICO_COOKIE_PATH.touch(exist_ok=True)


def _nico_cookie_has_session() -> bool:
    """nico_cookies.txt にログイン済みの user_session があるか。"""
    try:
        text = NICO_COOKIE_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    for line in text.splitlines():
        # yt-dlp は HttpOnly を #HttpOnly_ 付きで書き戻す
        raw = line[len("#HttpOnly_") :] if line.startswith("#HttpOnly_") else line
        if not raw or raw.startswith("#"):
            continue
        parts = raw.split("\t")
        if len(parts) >= 7 and parts[5] == "user_session" and parts[6]:
            return True
    return False


def _configured_niconico_account() -> tuple[str, str]:
    """music.niconico のメールとパスワード。ログには出さない。"""
    try:
        from MOMOKA.config.loader import load_merged_config

        account = (load_merged_config().get("music") or {}).get("niconico") or {}
    except Exception:
        return "", ""
    if not isinstance(account, dict):
        return "", ""
    return str(account.get("email") or ""), str(account.get("password") or "")

# YouTube用クッキーの候補パス（ユーザー指定名を優先し、旧名も互換として残す）
_YOUTUBE_COOKIE_CANDIDATES = (
    Path("./youtube_cookie.txt"),
    Path("./youtube_cookies.txt"),
)
# config から上書きされる任意のクッキーパス（未設定時は None）
_youtube_cookie_override: Optional[Path] = None
# BgUtils HTTP ProviderのURL（main.py起動時に設定される）
_bgutil_provider_base_url: Optional[str] = None
# yt-dlp 書き戻しで原本を壊さないための runtime コピー
_RUNTIME_COOKIE_PATH = _REPO_ROOT / "data" / "youtube_cookies.runtime.txt"


def set_youtube_cookie_path(path: Optional[str]) -> None:
    """config の youtube_cookie_file をモジュール設定へ反映する"""
    # モジュール全体で共有する上書きパスを更新するため global を宣言する
    global _youtube_cookie_override
    # 空文字や None の場合は上書きを解除する
    if not path:
        # 上書きパスをクリアする
        _youtube_cookie_override = None
        # 設定解除をログに残す
        logger.info("YouTube cookie path override cleared; using auto-detect.")
    else:
        # 相対パスはリポジトリルート基準へ解決する（起動 cwd ズレ対策）
        raw = Path(path)
        _youtube_cookie_override = raw if raw.is_absolute() else (_REPO_ROOT / raw)
        # 設定内容をログへ出力する
        logger.info(
            "YouTube cookie path override set to: %s",
            _youtube_cookie_override.resolve(),
        )
    # 指定パスが空でも、直下の cookie/cookies など他候補を含めてロードを試みる
    ensure_youtube_cookies_loaded(reason="config")


def ensure_youtube_cookies_loaded(*, reason: str = "startup") -> Dict[str, Any]:
    """
    プロジェクト直下（および config 指定）の非空 cookie 原本を検出し、
    runtime コピーへロードする。

    `/hotreload_yt_cookies` 無しでも起動時・再生時に有効になるための共通入口。
    """
    # 原本を解決する（youtube_cookie.txt / youtube_cookies.txt 両方候補）
    source = resolve_youtube_cookie_source_path()
    # 無ければ警告して終了する
    if source is None:
        logger.warning(
            "YouTube cookies not loaded (%s): no non-empty "
            "youtube_cookie.txt / youtube_cookies.txt "
            "(or music.youtube_cookie_file) under %s",
            reason,
            _REPO_ROOT,
        )
        return {
            "ok": False,
            "source": None,
            "runtime": None,
            "size": 0,
            "error": "source_missing_or_empty",
        }
    # runtime へコピーする
    runtime = _sync_runtime_cookie_copy()
    # コピー失敗
    if runtime is None:
        logger.warning(
            "YouTube cookies found but runtime copy failed (%s): source=%s",
            reason,
            source,
        )
        return {
            "ok": False,
            "source": str(source),
            "runtime": None,
            "size": int(source.stat().st_size),
            "error": "runtime_copy_failed",
        }
    # 成功を INFO で明示する（起動ログで確認しやすくする）
    size = int(source.stat().st_size)
    logger.info(
        "YouTube cookies loaded (%s): source=%s size=%s bytes → runtime=%s",
        reason,
        source,
        size,
        runtime,
    )
    # 結果辞書を返す
    return {
        "ok": True,
        "source": str(source),
        "runtime": str(runtime),
        "size": size,
        "error": None,
    }


def _cookie_path_candidates() -> list[Path]:
    """cookie 原本の探索候補をリポジトリルート基準の絶対 Path で返す。"""
    # 探索対象
    candidates: list[Path] = []
    # config 上書きが指定されているか判定する
    if _youtube_cookie_override is not None:
        # 上書きパスを最優先候補へ追加する
        candidates.append(_youtube_cookie_override)
    # 既定候補もルート基準へ揃える
    for raw in _YOUTUBE_COOKIE_CANDIDATES:
        # 絶対ならそのまま、相対ならリポジトリルート結合
        candidates.append(raw if raw.is_absolute() else (_REPO_ROOT / raw))
    # 返す
    return candidates


def resolve_youtube_cookie_source_path() -> Optional[Path]:
    """
    ユーザー管理の YouTube クッキー原本を解決する。
    runtime コピーは対象外。空ファイルは無効。
    """
    # runtime パス文字列（比較用）
    try:
        runtime_key = str(_RUNTIME_COOKIE_PATH.resolve())
    except OSError:
        runtime_key = str(_RUNTIME_COOKIE_PATH)
    # 重複を除きつつ候補を順に検査する
    seen = set()
    # 各候補パスを走査する
    for path in _cookie_path_candidates():
        # 解決済みの絶対パス文字列をキーにする
        try:
            key = str(path.resolve())
        except OSError:
            key = str(path)
        # runtime 自身は原本扱いにしない
        if key == runtime_key:
            continue
        # 既に検査済みならスキップする
        if key in seen:
            continue
        # 検査済み集合へ登録する
        seen.add(key)
        # ファイルが存在し、かつサイズが 0 より大きいか判定する
        try:
            if path.is_file() and path.stat().st_size > 0:
                # 有効な原本を返す
                return path.resolve()
        except OSError as e:
            logger.warning("Failed to inspect YouTube cookie file %s: %s", path, e)
    # 無し
    return None


def _sync_runtime_cookie_copy() -> Optional[Path]:
    """原本を data/youtube_cookies.runtime.txt へコピーしてそのパスを返す。"""
    # 原本を解決する
    source = resolve_youtube_cookie_source_path()
    # 無ければ失敗
    if source is None:
        return None
    try:
        # data ディレクトリを用意する
        _RUNTIME_COOKIE_PATH.parent.mkdir(parents=True, exist_ok=True)
        # 原本を runtime へ上書きコピーする（yt-dlp 書き戻し隔離）
        shutil.copy2(source, _RUNTIME_COOKIE_PATH)
        # 成功をログする（毎回の再生では debug、管理者 reload は別途 INFO）
        logger.debug(
            "YouTube cookie runtime copy refreshed: source=%s runtime=%s size=%s",
            source,
            _RUNTIME_COOKIE_PATH.resolve(),
            _RUNTIME_COOKIE_PATH.stat().st_size,
        )
        # runtime パスを返す
        return _RUNTIME_COOKIE_PATH.resolve()
    except OSError as e:
        # コピー失敗は警告
        logger.warning("Failed to refresh YouTube cookie runtime copy: %s", e)
        return None


def resolve_youtube_cookie_path() -> Optional[Path]:
    """
    yt-dlp に渡すクッキーパスを返す（常に runtime コピー）。
    呼び出すたびに原本から再コピーし、書き戻しで runtime が壊れても次回に備える。
    """
    # 原本→runtime を同期して返す
    return _sync_runtime_cookie_copy()


def reload_youtube_cookies(config_path: Optional[str] = None) -> Dict[str, Any]:
    """
    管理者コマンド用: cookie パスを再設定し runtime を作り直す。

    Returns:
        ok / source / runtime / size / error を含む辞書（パス文字列は絶対）。
    """
    # config パス指定があれば上書きを更新する（内部で ensure 済み）
    if config_path is not None:
        set_youtube_cookie_path(config_path)
        # set 内 ensure の結果を返す形に揃える
        source = resolve_youtube_cookie_source_path()
        if source is None:
            return {
                "ok": False,
                "source": None,
                "runtime": None,
                "size": 0,
                "error": "source_missing_or_empty",
            }
        if not (
            _RUNTIME_COOKIE_PATH.is_file() and _RUNTIME_COOKIE_PATH.stat().st_size > 0
        ):
            return {
                "ok": False,
                "source": str(source),
                "runtime": None,
                "size": int(source.stat().st_size),
                "error": "runtime_copy_failed",
            }
        runtime = _RUNTIME_COOKIE_PATH.resolve()
        logger.info(
            "YouTube cookies reloaded: source=%s runtime=%s size=%s",
            source,
            runtime,
            source.stat().st_size,
        )
        return {
            "ok": True,
            "source": str(source),
            "runtime": str(runtime),
            "size": int(source.stat().st_size),
            "error": None,
        }
    # パス指定なし: 現設定のまま再ロードする
    return ensure_youtube_cookies_loaded(reason="reload")


def set_bgutil_provider_base_url(base_url: Optional[str]) -> None:
    """BgUtils PO Token ProviderのURLを抽出APIとCLIへ共有する。"""
    # モジュール共有値を更新するためglobalを宣言する。
    global _bgutil_provider_base_url
    # 空値はProvider無効としてNoneへ正規化する。
    _bgutil_provider_base_url = base_url.rstrip("/") if base_url else None
    # 秘密値を含まない接続先だけを運用ログへ残す。
    logger.info(
        "BgUtils PO Token Provider URL: %s",
        _bgutil_provider_base_url or "disabled",
    )


def _apply_youtube_cookie(opts: dict) -> dict:
    """yt-dlp オプションへ YouTube クッキーを注入する（破壊的更新）"""
    # 有効なクッキーファイルを解決する
    cookie_path = resolve_youtube_cookie_path()
    # クッキーが解決できたか判定する
    if cookie_path is not None:
        # cookiefile オプションへ絶対パスを設定する（cwd 依存を避ける）
        opts["cookiefile"] = str(cookie_path.resolve())
        # 読み込み成功を INFO ログへ残す
        logger.info("Using YouTube cookiefile: %s", cookie_path.resolve())
    # 更新後のオプション辞書を返す
    return opts


# YouTube SABR 対策: format 候補は音声優先の 1 本に絞り、試行の直積を増やさない。
_FORMAT_TRIES: tuple[str, ...] = (
    "bestaudio*/best*",
)
# 単一 client 固定は default 失敗後のフォールバックに回す。
# mweb は cookie 付きだと CDN が 403 になりやすいので、cookie 試行には使わない。
_YOUTUBE_PLAYER_CLIENT_PRIMARY: list[str] = [
    "android",
    "tv_samsung",
    "visionos",
    "mweb",
]
# 403 / NO audio の再試行。画像しか無い web_safari には戻さない。
_YOUTUBE_PLAYER_CLIENT_FALLBACK: list[str] = [
    "android",
]
# 1 曲あたりの抽出試行上限（cookie × client の直積を抑える）
_EXTRACT_MAX_ATTEMPTS = 8
# cookie 有りへ進む判定に使うログイン / bot / 年齢制限マーカー
_COOKIE_FALLBACK_MARKERS: tuple[str, ...] = (
    "sign in to confirm",
    "confirm you're not a bot",
    "confirm youre not a bot",
    "confirm you’re not a bot",
    "use --cookies",
    "login required",
    "age-restricted",
    "age restricted",
    "inappropriate for some users",
    "members-only",
    "join this channel",
    "please sign in",
)
# 外部モジュール向けの公開エイリアス
YOUTUBE_PLAYER_CLIENT_PRIMARY = _YOUTUBE_PLAYER_CLIENT_PRIMARY
YOUTUBE_PLAYER_CLIENT_FALLBACK = _YOUTUBE_PLAYER_CLIENT_FALLBACK
# パイプ失敗時の同一曲リトライ上限
YOUTUBE_PIPE_RETRY_LIMIT = 3
# 連続 NO audio でキュー消費を止める閾値
NO_AUDIO_HALT_THRESHOLD = 3


def _youtube_supported_clients() -> set[str]:
    """実機 yt-dlp が知っている player_client 名を返す。未知 client で全滅させない。"""
    # 取得できた client 名を入れる
    names: set[str] = set()
    try:
        # 新しい yt-dlp の内部テーブルを優先する
        from yt_dlp.extractor.youtube._base import INNERTUBE_CLIENTS

        # キーを文字列化して集合へ入れる
        names.update(str(key) for key in INNERTUBE_CLIENTS.keys())
    except Exception:
        # import 失敗時は空のまま保守的な既知名へ落とす
        names = set()
    # テーブルが取れなければ、今回確認済みの候補だけを使う
    if not names:
        # 未知バージョンでも全滅しない最小集合
        names = {
            "android",
            "mweb",
            "web",
            "web_embedded",
            "tv_samsung",
            "tv_downgraded",
            "visionos",
        }
    # 対応 client 集合を返す
    return names


def _client_spec_supported(clients: Optional[list[str]]) -> bool:
    """player_client 指定が実機 yt-dlp で使えるか判定する。None は default。"""
    # 未指定は yt-dlp default なので常に可
    if not clients:
        # default 試行を許可する
        return True
    # 実機が対応する client 名
    supported = _youtube_supported_clients()
    # 指定トークンを1つずつ見る
    for raw in clients:
        # 前後空白を除く
        token = str(raw).strip()
        # 空トークンは不正
        if not token:
            # この指定は使わない
            return False
        # default キーワードは除外指定の起点として許可する
        if token == "default":
            # 次のトークンへ
            continue
        # -client 形式は除外指定
        name = token[1:] if token.startswith("-") else token
        # 未知 client 名ならこの指定全体を捨てる
        if name not in supported:
            # 全滅防止のため不採用
            return False
    # すべて既知なら採用する
    return True


def youtube_extract_client_tries() -> list[Optional[list[str]]]:
    """抽出で試す player_client 列。先頭は default、続けて除外指定と単一 client。"""
    # default（未指定）を先頭に置く
    tries: list[Optional[list[str]]] = [None]
    # SABR 化しやすい web_embedded を default から外す指定
    minus_embedded = ["default", "-web_embedded"]
    # 実機が対応するときだけ追加する
    if _client_spec_supported(minus_embedded):
        # default の次候補にする
        tries.append(minus_embedded)
    # 単一 client は default 失敗後のフォールバック
    for client in list(_YOUTUBE_PLAYER_CLIENT_PRIMARY) + list(
        _YOUTUBE_PLAYER_CLIENT_FALLBACK
    ):
        # 未知 client は飛ばす
        if not _client_spec_supported([client]):
            # 次候補へ
            continue
        # すでに同じ単一指定があれば重複させない
        if [client] in tries:
            # 次へ
            continue
        # 単一 client を追加する
        tries.append([client])
    # 試行列を返す
    return tries


def _is_bad_youtube_combo(
    clients: Optional[list[str]],
    use_cookies: bool,
) -> bool:
    """既知の悪い組み合わせ（mweb + cookie）なら True。"""
    # cookie 無しならこの判定では落とさない
    if not use_cookies:
        # 悪い組み合わせではない
        return False
    # client 未指定は default なので対象外
    if not clients:
        # 悪い組み合わせではない
        return False
    # mweb を含む cookie 試行は CDN 403 になりやすい
    return any(str(name).strip() == "mweb" for name in clients)


def _needs_cookie_fallback(error: BaseException) -> bool:
    """bot 判定・年齢制限・ログイン必須なら cookie フォールバック対象。"""
    # 比較用に小文字化する
    message = str(error).lower()
    # マーカーのいずれかを含めば cookie 再試行する
    return any(marker in message for marker in _COOKIE_FALLBACK_MARKERS)


def _detect_js_runtimes() -> dict:
    """
    PATH 上の JS ランタイムを検出し、yt-dlp の js_runtimes 辞書を返す。
    deno を優先し、無ければ node を有効化する。
    """
    # 有効化するランタイム設定を格納する
    runtimes: dict = {}
    # Deno が PATH にあれば最優先で有効化する（yt-dlp 推奨）
    if shutil.which("deno"):
        # deno を空設定で有効化する
        runtimes["deno"] = {}
    # Node.js があればフォールバックとして有効化する
    if shutil.which("node"):
        # node を空設定で有効化する
        runtimes["node"] = {}
    # どちらも無い場合は deno をデフォルト指定のまま残す（未インストール警告は別途出す）
    if not runtimes:
        # yt-dlp 既定と同じく deno キーだけ置く
        runtimes["deno"] = {}
    # 検出結果を返す
    return runtimes


def _log_ejs_readiness() -> None:
    """YouTube EJS（JS チャレンジ解決）の準備状況をログへ出す。"""
    # 2025.5 系は n 署名が解けず googlevideo が 403 になる
    ytdlp_version = getattr(getattr(yt_dlp, "version", None), "__version__", "unknown")
    # 要件と同じ下限。これより古いと音声 URL が 403 になる
    version_parts: list[int] = []
    # 数字だけを拾って比較する
    for piece in str(ytdlp_version).split("."):
        # 接尾辞が付いたセグメントは数字部分だけ使う
        digits = "".join(ch for ch in piece if ch.isdigit())
        # 数字が尽きたら終了する
        if not digits:
            break
        version_parts.append(int(digits))
    # 古い yt-dlp は再生不能なので起動時に知らせる
    if tuple(version_parts) < (2026, 11, 23):
        logger.warning(
            "yt-dlp %s is too old for current YouTube signatures (need >=2026.11.23). "
            "Upgrade with: py -3.11 -m pip install -U \"yt-dlp[default]>=2026.11.23\"",
            ytdlp_version,
        )
    else:
        logger.info("yt-dlp %s", ytdlp_version)
    # Deno / Node の有無を確認する
    has_deno = bool(shutil.which("deno"))
    has_node = bool(shutil.which("node"))
    # 準備 OK の場合
    if has_deno or has_node:
        # 利用可能なランタイムを INFO で残す
        logger.info(
            "YouTube EJS: JS runtime available (deno=%s, node=%s)",
            has_deno,
            has_node,
        )
        # 処理を終了する
        return
    # ランタイムが無い場合は再生失敗の主因になり得るため強く警告する
    logger.warning(
        "YouTube EJS: No JS runtime found on PATH. "
        "Install Deno (recommended: https://deno.land) or Node.js 22+, "
        "then restart the bot. See https://github.com/yt-dlp/yt-dlp/wiki/EJS"
    )


# モジュール読込時に EJS 準備状況を一度だけログする
_log_ejs_readiness()


def apply_youtube_ejs_opts(opts: dict) -> dict:
    """
    任意の yt-dlp オプションへ YouTube EJS 設定を注入する。
    メディアダウンローダー等、COMMON_YTDL_OPTS を使わない箇所向け。
    """
    # 呼び出し元の辞書を壊さないようコピーする
    merged = opts.copy()
    # JS ランタイムが未指定なら検出結果を入れる
    merged.setdefault("js_runtimes", _detect_js_runtimes())
    # EJS リモート取得が未指定なら GitHub を許可する
    merged.setdefault("remote_components", ["ejs:github"])
    # 2026.11.23 より前の yt-dlp でも既知の n challenge 破損を避ける
    extractor_args = {
        key: value.copy() if isinstance(value, dict) else value
        for key, value in (merged.get("extractor_args") or {}).items()
    }
    youtube_args = dict(extractor_args.get("youtube") or {})
    youtube_args.setdefault("player_js_variant", ["tv"])
    extractor_args["youtube"] = youtube_args
    merged["extractor_args"] = extractor_args
    # 注入後のオプションを返す
    return merged


def _merge_youtube_extractor_args(
    opts: dict,
    player_clients: Optional[list[str]],
) -> dict:
    """既存Provider設定を壊さずYouTube clientだけを更新する。"""
    # 呼び出し元を破壊しない浅いコピーを作成する。
    merged = opts.copy()
    # extractor_args全体をキー単位で複製する。
    extractor_args = {
        key: value.copy() if isinstance(value, dict) else value
        for key, value in (opts.get("extractor_args") or {}).items()
    }
    # YouTube固有設定を独立した辞書として複製する。
    youtube_args = dict(extractor_args.get("youtube") or {})
    # 既知の YouTube player n challenge 破損を避ける（新しい yt-dlp では既定値）。
    youtube_args.setdefault("player_js_variant", ["tv"])
    # クライアント指定がある場合だけ単一候補を設定する。
    if player_clients:
        # yt-dlp Python APIが要求する文字列リストを保存する。
        youtube_args["player_client"] = list(player_clients)
    else:
        # default試行では既存のclient固定だけを解除する。
        youtube_args.pop("player_client", None)
    # YouTube設定が残る場合だけキーを保持する。
    if youtube_args:
        # 他のYouTube設定を維持したまま更新する。
        extractor_args["youtube"] = youtube_args
    else:
        # 空辞書はyt-dlpへ渡さない。
        extractor_args.pop("youtube", None)
    # Provider有効時はHTTP pluginの接続先を注入する。
    if _bgutil_provider_base_url:
        # plugin仕様に従い値を文字列リストで渡す。
        extractor_args["youtubepot-bgutilhttp"] = {
            "base_url": [_bgutil_provider_base_url],
        }
    # 結果がある場合だけextractor_argsを設定する。
    if extractor_args:
        # 深くマージした設定を反映する。
        merged["extractor_args"] = extractor_args
    else:
        # 空の場合はキー自体を除去する。
        merged.pop("extractor_args", None)
    # 統合済みオプションを返す。
    return merged


def is_youtube_media_url(url: Optional[str]) -> bool:
    """YouTube / googlevideo の URL かどうかを判定する。"""
    # 空なら False
    if not url:
        return False
    # 小文字化して判定する
    lower = url.lower()
    # YouTube 関連ホストを含むか返す
    return any(
        host in lower
        for host in (
            "youtube.com",
            "youtu.be",
            "googlevideo.com",
            "youtube-nocookie.com",
        )
    )


# yt-dlp KnownDRMIE と同等の主要ホスト（再試行・ログ汚染を事前に防ぐ）
_KNOWN_DRM_HOST_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(p, re.IGNORECASE)
    for p in (
        r"open\.spotify\.com",
        r"music\.amazon\.",
        r"deezer\.com",
        r"tv\.apple\.com",
        r"primevideo\.com",
        r"(?:[\w.]+\.)?disneyplus\.com",
        r"hulu\.com",
        r"netflix\.com",
        r"paramountplus\.com",
        r"(?:beta\.)?crunchyroll\.com",
        r"play\.hbomax\.com",
        r"peacocktv\.com",
        r"video\.unext\.jp",
        r"fod\.fujitv\.co\.jp",
        r"tv\.rakuten\.co\.jp",
        r"www\.web\.nhk",
    )
)

# DRM / 非対応 / 永続失敗の例外メッセージに含まれる判定用キーワード
_NON_RETRYABLE_EXTRACTOR_MARKERS: tuple[str, ...] = (
    "DRM protection",
    "known to use DRM",
    "primarily used for piracy",
    "will not be supported",
    "is not supported and will not be supported",
    "Video unavailable",
    "This video is not available",
    "Private video",
    "has been removed",
    "Unsupported URL",
    "No suitable extractor",
)


def is_known_drm_url(url_or_query: Optional[str]) -> bool:
    """yt-dlp が DRM 非対応とみなす主要サイト URL かどうか。"""
    # 空入力は対象外とする
    if not url_or_query:
        # DRM URL ではない
        return False
    # ホスト照合のため小文字化する
    lower = url_or_query.lower()
    # 既知 DRM ホストパターンのいずれかに一致するか返す
    return any(pattern.search(lower) for pattern in _KNOWN_DRM_HOST_PATTERNS)


def _is_non_retryable_extractor_error(error: BaseException) -> bool:
    """format / player_client 再試行しても意味がない抽出エラーか判定する。"""
    # 例外メッセージを文字列化する
    message = str(error)
    # DRM / 非対応 / 動画利用不可系の文言を含むか返す
    return any(marker in message for marker in _NON_RETRYABLE_EXTRACTOR_MARKERS)


def _unsupported_media_user_message(url_or_query: str, cause: Optional[BaseException] = None) -> str:
    """原因に応じたユーザー向け短い説明文を組み立てる。"""
    # 原因メッセージを文字列化する
    cause_text = str(cause) if cause is not None else ""
    # 動画そのものが利用できない場合
    if any(
        marker in cause_text
        for marker in (
            "Video unavailable",
            "This video is not available",
            "Private video",
            "has been removed",
        )
    ):
        # 削除・非公開・地域制限などを案内する
        return (
            "この動画は再生できません（削除・非公開・地域制限など）。"
            f" (query: {url_or_query})"
        )
    # URL 自体が yt-dlp 非対応の場合
    if any(
        marker in cause_text
        for marker in ("Unsupported URL", "No suitable extractor")
    ):
        # 対応 URL または曲名検索を案内する
        return (
            "この URL は再生に対応していません。"
            " YouTube / ニコニコ動画などの対応 URL、または曲名検索を使ってください。"
            f" (query: {url_or_query})"
        )
    # DRM / その他非対応の既定文言
    return (
        "この URL は DRM 保護または非対応サイトのため再生できません。"
        " YouTube / ニコニコ動画などの対応 URL、または曲名検索を使ってください。"
        f" (query: {url_or_query})"
    )


def _raise_unsupported_media(url_or_query: str, cause: Optional[BaseException] = None) -> None:
    """ユーザー向けの DRM / 非対応メッセージ付き例外を送出する。"""
    # Discord 等に出す短い説明文を組み立てる
    message = _unsupported_media_user_message(url_or_query, cause)
    # 原因例外がある場合はチェーンして送出する
    if cause is not None:
        # 元例外を保持したまま送出する
        raise UnsupportedMediaError(message) from cause
    # 原因が無い場合はそのまま送出する
    raise UnsupportedMediaError(message)


# パイプ再生は音声コンテナを先に流す。
# best* や映像+音声の結合（137+251 等）は、非シークのパイプ上で
# ファイル全体を ffmpeg のメモリに載せ、映像デコーダ経由で VRAM も使う。
# 音声 URL が無いときだけ、単一ファイルの 720p 以下を最後の手段にする。
_PIPE_AUDIO_CHAIN = (
    "bestaudio[ext=webm]/"
    "bestaudio[acodec=opus]/"
    "bestaudio[ext=m4a]/"
    "bestaudio[acodec!=none][vcodec=none]/"
    "bestaudio*"
)
# filesize 条件だけだと、サイズ未報告の itag 18 が落ちてパイプが無音になる。
# 18 を明示し、残りは 720p 以下の単一ファイルに限る。結合（137+251）は含めない。
_PIPE_SMALL_PROGRESSIVE = (
    "18/"
    "best[acodec!=none][vcodec!=none][height<=720]/"
    "best[acodec!=none][vcodec!=none][filesize<512M]"
)
_PIPE_FORMAT_DEFAULT = f"{_PIPE_AUDIO_CHAIN}/{_PIPE_SMALL_PROGRESSIVE}"
# 音声だけの長時間配信を落としすぎない上限。映像の数 GB 落ちはここで止める。
_PIPE_MAX_FILESIZE = "512M"


def _is_audio_only_format(fmt: dict) -> bool:
    """vcodec が無く、音声コーデックがある形式か。"""
    # 音声コーデックが無ければ再生パイプに使えない
    acodec = fmt.get("acodec")
    # none や空は音声なし
    if not isinstance(acodec, str) or acodec.strip() in ("", "none"):
        # 音声だけの形式ではない
        return False
    # 映像コーデック未設定は音声のみとみなす
    vcodec = fmt.get("vcodec")
    # キーが無い、または none なら映像トラックは無い
    if vcodec is None or (isinstance(vcodec, str) and vcodec.strip() in ("", "none")):
        # パイプへ渡してよい
        return True
    # avc1 / vp9 等はファイル全体のバッファとデコーダ起動の原因になる
    return False


def _sanitize_pipe_format_spec(format_spec: Optional[str]) -> Optional[str]:
    """抽出結果の format を、単一の音声 ID 以外はパイプへ渡さない。"""
    # 未指定はそのまま既定チェーンに任せる
    if not isinstance(format_spec, str):
        # 追加の優先 ID は無い
        return None
    # 前後空白を除いた指定
    fmt = format_spec.strip()
    # 空、結合（video+audio）、セレクタ列は既定チェーン側で扱う
    if not fmt or "+" in fmt or "/" in fmt:
        # 映像結合や best* の混入を防ぐ
        return None
    # 大小を無視して危険なセレクタ名を弾く
    lowered = fmt.lower()
    # best / best* は最大映像になる
    if lowered in {"best", "best*", "b", "b*"} or "bestvideo" in lowered or lowered.startswith("bv"):
        # パイプの優先 format には使わない
        return None
    # 単一の format ID（例: 251）だけを優先指定として返す
    return fmt


def youtube_pipe_use_cookies(*, retry: bool) -> bool:
    """再生パイプにログイン cookie を載せるか。初回は外し、再試行だけ使う。"""
    # 失敗した再試行は年齢制限やログイン必須のために cookie を付ける
    if retry:
        return True
    # PO Token がある初回は cookie を載せない。visitor とトークンがずれて 403 になるため。
    if _bgutil_provider_base_url:
        return False
    # トークンが無い環境は初回から cookie を使う
    return True


def youtube_alternate_pipe_clients(
    failed_clients: Optional[list[str]] = None,
) -> list[str]:
    """
    パイプ再生失敗後に試す単一 player_client を返す。
    互換 API。新規経路は youtube_pipe_retry_plan() を使う。
    """
    # 直前に失敗した client 名を集合化する
    failed = {str(name).strip() for name in (failed_clients or []) if name}
    # default 失敗後の単一 client 候補
    ordered = list(_YOUTUBE_PLAYER_CLIENT_PRIMARY) + list(
        _YOUTUBE_PLAYER_CLIENT_FALLBACK
    )
    # 失敗済みでない最初の対応 client を単一指定で返す
    for client in ordered:
        # 未知 client は飛ばす
        if not _client_spec_supported([client]):
            # 次候補へ
            continue
        # 既にパイプで落ちた client は飛ばす
        if client not in failed:
            # 1 client だけ返す（複数混在を避ける）
            return [client]
    # 候補を使い切った場合は対応済み FALLBACK、無ければ android
    if _YOUTUBE_PLAYER_CLIENT_FALLBACK and _client_spec_supported(
        list(_YOUTUBE_PLAYER_CLIENT_FALLBACK)
    ):
        # 静的 FALLBACK を複製して返す
        return list(_YOUTUBE_PLAYER_CLIENT_FALLBACK)
    # 最終手段
    return ["android"]


def _pipe_combo_key(
    clients: Optional[list[str]],
    use_cookies: bool,
) -> tuple[Optional[tuple[str, ...]], bool]:
    """試行済み判定用に client 列と cookie 有無を正規化する。"""
    # 未指定は default として None キーにする
    client_key = tuple(str(name) for name in clients) if clients else None
    # cookie は bool に揃える
    return client_key, bool(use_cookies)


def youtube_pipe_retry_plan(
    tried: Optional[list[tuple[Optional[list[str]], bool]]] = None,
) -> list[tuple[Optional[list[str]], bool]]:
    """
    パイプ失敗時に試す組み合わせ列を返す。
    例: default・cookie 無し → default・cookie 有り → 代替 client・cookie 無し。
    mweb + cookie は入れず、試行済み組み合わせも繰り返さない。
    """
    # 試行済みキー集合
    seen = {
        _pipe_combo_key(clients, cookies)
        for clients, cookies in (tried or [])
    }
    # 候補列を組み立てる
    planned: list[tuple[Optional[list[str]], bool]] = []
    # 基本順: default cookie 無し、default cookie 有り、除外 default、単一 client cookie 無し
    candidates: list[tuple[Optional[list[str]], bool]] = [
        (None, False),
        (None, True),
        (["default", "-web_embedded"], False),
        (["android"], False),
        (["tv_samsung"], False),
        (["visionos"], False),
        (["mweb"], False),
        (["android"], True),
    ]
    # 候補を順に採用する
    for clients, use_cookies in candidates:
        # 実機が知らない client 指定は飛ばす
        if not _client_spec_supported(clients):
            # 次候補へ
            continue
        # 既知の悪い組み合わせは列に入れない
        if _is_bad_youtube_combo(clients, use_cookies):
            # 次候補へ
            continue
        # 正規化キー
        key = _pipe_combo_key(clients, use_cookies)
        # 試行済みは繰り返さない
        if key in seen:
            # 次候補へ
            continue
        # 採用する
        planned.append((list(clients) if clients else None, use_cookies))
        # 同じ計画内でも重複させない
        seen.add(key)
    # 未試行の組み合わせ列を返す
    return planned


def next_youtube_pipe_retry(
    tried: Optional[list[tuple[Optional[list[str]], bool]]] = None,
) -> Optional[tuple[Optional[list[str]], bool]]:
    """未試行の次リトライ組み合わせを1件返す。無ければ None。"""
    # 計画列の先頭を取る
    plan = youtube_pipe_retry_plan(tried)
    # 候補が無ければ打ち切り
    if not plan:
        # リトライ不可
        return None
    # 次の1件を返す
    return plan[0]


def build_ytdlp_pipe_command(
    webpage_url: str,
    *,
    player_clients: Optional[list[str]] = None,
    format_spec: Optional[str] = None,
    use_cookies: Optional[bool] = None,
    section_start_seconds: float = 0.0,
) -> list[str]:
    """
    FFmpeg へ標準出力パイプするための yt-dlp CLI コマンドを組み立てる。
    直接 googlevideo URL を FFmpeg に渡すと 403 になるため、yt-dlp 経由で取得する。
    format_spec / player_clients / use_cookies には抽出 API 側で
    実際に成功した組み合わせを渡すことで CLI 再抽出の失敗を防ぐ。
    音声コンテナを優先し、無いときだけ 720p 以下の単一ファイルへ落とす。
    video+audio の結合は stdout へ流さない。
    section_start_seconds > 0 のときは --download-sections で途中から取り、
    長時間曲の途中再開で先頭から再取得しないようにする。
    """
    # 未指定なら yt-dlp default を使い、web_embedded 固定へ戻さない
    clients = list(player_clients) if player_clients else None
    # CLI 向けにカンマ区切りへ変換する（default 時は空）
    client_arg = ",".join(clients) if clients else "default"
    # 抽出が選んだ単一の音声 ID だけを優先し、映像 ID は捨てる
    safe_format = _sanitize_pipe_format_spec(format_spec)
    # 捨てた指定は運用ログに残す（best や 137+251 が来ていた証拠）
    if isinstance(format_spec, str) and format_spec.strip() and safe_format is None:
        # 再生は続行し、音声チェーンへフォールバックする
        logger.info(
            "Ignoring non-audio pipe format %s; using audio-only chain",
            format_spec.strip(),
        )
    # 既定は音声優先。単一ファイルのプログレッシブは末尾だけ
    fmt = _PIPE_FORMAT_DEFAULT
    # 成功した音声 ID があれば先頭で試す（映像付き ID はここには来ない）
    if safe_format and safe_format != _PIPE_FORMAT_DEFAULT:
        # その ID が全滅したときだけ既定チェーンへ進む
        fmt = f"{safe_format}/{_PIPE_FORMAT_DEFAULT}"
    # 途中再開位置（秒）。負値は先頭扱い
    section_start = max(0.0, float(section_start_seconds or 0.0))
    # パイプがどの形式を要求したかを残す（cookie は出さない）
    logger.info(
        "yt-dlp pipe selector format=%s clients=%s section_start=%.1fs",
        fmt,
        client_arg,
        section_start,
    )
    # PATH 上の JS ランタイム名をカンマ連結する（EJS 解決に必須）
    js_runtime_names = ",".join(_detect_js_runtimes().keys()) or "deno"
    # 現在の Python で yt_dlp モジュールを起動する
    cmd: list[str] = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--quiet",
        "--no-warnings",
        "--no-playlist",
        "--no-part",
        # 断片の同時取得は 1 本に固定し、断片バッファの並列膨張を防ぐ
        "--concurrent-fragments",
        "1",
        # ダウンローダの書き込みバッファを小さく保つ
        "--buffer-size",
        "16K",
        # Content-Length が分かる巨大ファイルは落とさずに打ち切る
        "--max-filesize",
        _PIPE_MAX_FILESIZE,
        # 一時的な HTTP エラーや断片欠落に備えて再試行する
        "--retries",
        "5",
        # HLS / DASH 断片も同様に再試行する
        "--fragment-retries",
        "5",
        # 403 直後の即再試行を少し間隔を空けて緩和する
        "--retry-sleep",
        "http:1",
        "-f",
        fmt,
        "-o",
        "-",
        # YouTube JS チャレンジ解決用ランタイムを明示する（未指定だとパイプ側で欠落しやすい）
        "--js-runtimes",
        js_runtime_names,
        "--remote-components",
        "ejs:github",
        # extract API 側と同様に player_js_variant=tv を付け、CLI 再抽出だけの bot 検出を減らす
        "--extractor-args",
        (
            f"youtube:player_client={client_arg};player_js_variant=tv"
            if clients
            else "youtube:player_js_variant=tv"
        ),
    ]
    # 途中再開時はセクション指定で先頭からの再パイプを避ける
    if section_start > 0.5:
        # 秒単位で開始〜末尾までを取る（小数は切り捨て秒）
        start_sec = int(section_start)
        # yt-dlp の *START-END 書式（END=inf で末尾まで）
        cmd.extend(
            [
                "--download-sections",
                f"*{start_sec}-inf",
                # キーフレーム境界でのずれを許容して区間切りを安定させる
                "--force-keyframes-at-cuts",
            ]
        )
    # Provider有効時はパイプ側の再抽出にも同じ接続先を渡す。
    if _bgutil_provider_base_url:
        # plugin固有引数を別のextractor-argsとして追加する。
        cmd.extend(
            [
                "--extractor-args",
                "youtubepot-bgutilhttp:"
                f"base_url={_bgutil_provider_base_url}",
            ]
        )
    # True: 403 再試行で cookie を強制。False: 付けない。
    # None: Provider がある初回は付けず、Provider が無いときだけ cookie を使う。
    if use_cookies is True:
        attach_cookies = True
    elif use_cookies is False:
        attach_cookies = False
    else:
        attach_cookies = _bgutil_provider_base_url is None
    if attach_cookies:
        cookie_path = resolve_youtube_cookie_path()
        if cookie_path is not None:
            cmd.extend(["--cookies", str(cookie_path.resolve())])
            logger.info("yt-dlp pipe using cookies")
        elif use_cookies is True:
            logger.info("yt-dlp pipe cookie retry requested but no cookie file is available")
    elif _bgutil_provider_base_url:
        logger.info("yt-dlp pipe skipping cookies; PO token provider is active")
    # 対象の動画ページ URL を末尾に追加する
    cmd.append(webpage_url)
    # 完成したコマンドリストを返す
    return cmd


def _extract_once(opts: dict, url: str, *, download: bool):
    """単発の yt-dlp 抽出。成功時は (info, opts, cookiejar) を返す。"""
    # コンテキストマネージャで yt-dlp を初期化する
    with yt_dlp.YoutubeDL(opts) as ytdl:
        # 指定 URL からメタデータを抽出する
        info = ytdl.extract_info(url, download=download)
        # ニコニコ等でクッキーを保存する必要がある場合に備え cookiejar を退避する
        cookiejar = getattr(ytdl, "cookiejar", None)
    # 抽出結果と実際に使ったオプション、cookiejar を返す
    return info, opts, cookiejar


def _codec_present(value: Any) -> bool:
    """コーデック文字列が実在するか。none / 空は無し。"""
    # 文字列以外は無し
    if not isinstance(value, str):
        # コーデック無し
        return False
    # none と空白は無し
    return value.strip() not in ("", "none")


def _is_storyboard_format(fmt: dict) -> bool:
    """storyboard / mhtml / コーデック無し形式か。"""
    # format_id を文字列化する
    format_id = str(fmt.get("format_id") or "")
    # protocol を小文字化する
    protocol = str(fmt.get("protocol") or "").lower()
    # sb* と mhtml は再生対象外
    if format_id.startswith("sb") or protocol == "mhtml":
        # storyboard
        return True
    # 音声も映像も無い形式は再生に使えない
    if not _codec_present(fmt.get("acodec")) and not _codec_present(fmt.get("vcodec")):
        # コーデック無し
        return True
    # 通常フォーマット
    return False


def _format_has_media_url(fmt: dict) -> bool:
    """実 url または manifest_url があり、DRM でないか。"""
    # DRM は除外する
    if fmt.get("has_drm"):
        # URL があっても使わない
        return False
    # 直接 URL か manifest があれば可
    return bool(fmt.get("url") or fmt.get("manifest_url"))


def _extract_info_entry(info: Optional[dict]) -> Optional[dict]:
    """プレイリストなら先頭、単体なら info 自体を返す。"""
    # 情報が無ければ None
    if not info:
        # エントリ無し
        return None
    # プレイリスト先頭を優先する
    if info.get("_type") == "playlist" and info.get("entries"):
        # 先頭エントリ
        entry = info.get("entries")[0]
        # 辞書以外は無効
        return entry if isinstance(entry, dict) else None
    # 単体エントリ
    return info


def _selected_format_dicts(entry: dict) -> list[dict]:
    """選択された requested_formats、無ければ entry 自体を返す。"""
    # 結合前の選択結果
    requested = [
        item
        for item in (entry.get("requested_formats") or [])
        if isinstance(item, dict)
    ]
    # 選択結果があればそれを使う
    if requested:
        # requested_formats を返す
        return requested
    # 単一選択として entry を見る
    return [entry]


def _selected_audio_formats(entry: dict) -> list[dict]:
    """選択フォーマットのうち、音声コーデックと実 URL を持つもの。"""
    # 採用した音声フォーマット
    selected: list[dict] = []
    # 選択結果を走査する
    for fmt in _selected_format_dicts(entry):
        # storyboard は数えない
        if _is_storyboard_format(fmt):
            # 次へ
            continue
        # 音声コーデックが無ければ対象外（映像のみは不可）
        if not _codec_present(fmt.get("acodec")):
            # 次へ
            continue
        # 実 URL が無ければ SABR 欠落とみなす
        if not _format_has_media_url(fmt):
            # 次へ
            continue
        # 音声のみ、または音声付き progressive を採用する
        selected.append(fmt)
    # 条件を満たした選択フォーマット
    return selected


def _selected_audio_url(entry: dict) -> Optional[str]:
    """選択された音声フォーマットの実 URL。無ければ None。"""
    # 条件を満たす先頭を使う
    for fmt in _selected_audio_formats(entry):
        # 直接 URL を優先する
        url = fmt.get("url") or fmt.get("manifest_url")
        # 文字列なら返す
        if isinstance(url, str) and url.strip():
            # 署名付き URL 本体
            return url
    # 音声 URL 無し
    return None


def _info_has_format_list(info: Optional[dict]) -> bool:
    """詳細抽出で formats / requested_formats が載っているか。"""
    # エントリを取る
    entry = _extract_info_entry(info)
    # エントリが無ければ False
    if not entry:
        # format 一覧無し
        return False
    # どちらかがあれば詳細抽出とみなす
    return bool(entry.get("formats") or entry.get("requested_formats"))


def _legacy_entry_has_playable_url(entry: dict) -> bool:
    """フラット抽出やニコニコ向けの従来判定。formats が無いときの互換。"""
    # DRM は不可
    if entry.get("has_drm"):
        # 再生不可
        return False
    # 直接 URL があれば可（フラットの webpage URL を含む）
    if entry.get("url"):
        # 再生可能扱い
        return True
    # requested_formats のいずれかに URL があれば可
    requested = entry.get("requested_formats") or []
    # 1件でも実 URL があれば可
    if any(
        (item.get("url") or item.get("manifest_url")) and not item.get("has_drm")
        for item in requested
        if isinstance(item, dict)
    ):
        # 再生可能
        return True
    # formats 一覧のどれかに URL があれば可
    formats = entry.get("formats") or []
    # 従来どおり1件でもあれば可
    return any(
        (item.get("url") or item.get("manifest_url")) and not item.get("has_drm")
        for item in formats
        if isinstance(item, dict)
    )


def _entry_has_playable_url(
    info: Optional[dict],
    *,
    require_selected_audio: bool = False,
) -> bool:
    """抽出結果に再生可能な URL があるか判定する。"""
    # エントリを取り出す
    entry = _extract_info_entry(info)
    # エントリが空なら再生不可
    if not entry:
        # 再生不可
        return False
    # エントリ自体がDRM指定なら再生対象にしない。
    if entry.get("has_drm"):
        # DRM形式を成功扱いしない。
        return False
    # YouTube 詳細抽出では、選択された音声フォーマットの実 URL だけを見る
    if require_selected_audio:
        # storyboard や映像のみの URL では成功にしない
        return bool(_selected_audio_formats(entry))
    # formats が無いフラット結果などは従来判定を残す
    return _legacy_entry_has_playable_url(entry)


def _selected_format_log_fields(info: Optional[dict]) -> dict:
    """extract OK ログ用に、選択 format の要約を作る。署名付き URL は出さない。"""
    # エントリを取る
    entry = _extract_info_entry(info) or {}
    # 選択フォーマット
    selected = _selected_format_dicts(entry) if entry else []
    # 先頭の選択結果を代表にする
    primary = selected[0] if selected else entry
    # 音声 URL の有無
    has_audio_url = bool(_selected_audio_formats(entry)) if entry else False
    # ログ用の安全な要約
    return {
        "format_id": primary.get("format_id") or entry.get("format_id"),
        "acodec": primary.get("acodec") or entry.get("acodec"),
        "vcodec": primary.get("vcodec") or entry.get("vcodec"),
        "protocol": primary.get("protocol") or entry.get("protocol"),
        "audio_url": has_audio_url,
        "pipe_format": _selected_format_spec(entry) if entry else None,
    }


def _selected_format_spec(entry: dict, fallback: Optional[str] = None) -> Optional[str]:
    """パイプへ渡せる音声だけの format ID。映像や video+audio 結合は返さない。"""
    # 未使用でも呼び出し互換のため受け取る
    del fallback
    # 結合結果に含まれる各形式から、音声だけの ID を探す
    for item in entry.get("requested_formats") or []:
        # 辞書以外は format 情報として扱わない
        if not isinstance(item, dict):
            # 次の要素へ
            continue
        # CLI が単体指定できる ID
        format_id = item.get("format_id")
        # 結合記号入り ID は両方ダウンロードしてから mux するため除外する
        if not format_id or "+" in str(format_id):
            # この要素はパイプ優先に使わない
            continue
        # vcodec が無いものだけ採用する
        if _is_audio_only_format(item):
            # 最初の音声 ID を返す（映像 ID は結合しない）
            return str(format_id).strip()
    # 単一形式のときだけ、エントリ自身のコーデックを見る
    format_id = entry.get("format_id")
    # 文字列かつ結合指定でない場合に限る
    if isinstance(format_id, str) and format_id.strip() and "+" not in format_id:
        # 音声のみならその ID をパイプの優先指定にする
        if _is_audio_only_format(entry):
            # 前後空白を除いて返す
            return format_id.strip()
    # 映像 ID や best* は返さず、パイプ側の音声チェーンに任せる
    return None


def _prepare_extract_trial(
    opts: dict,
    *,
    fmt: str,
    clients: Optional[list[str]],
    use_cookies: bool,
    resolve_stream: bool,
) -> dict:
    """1回分の抽出オプションを組み立てる。"""
    # 試行用にオプションをコピーする
    trial = opts.copy()
    # フォーマット指定を上書きする
    trial["format"] = fmt
    # 再試行を速くするためスリープを無効化する
    trial["sleep_interval"] = 0
    # 最大スリープも切る
    trial["max_sleep_interval"] = 0
    # リクエスト間スリープも切る
    trial["sleep_interval_requests"] = 0
    # フォールバック試行中は yt-dlp 本体の冗長 ERROR を抑える
    trial["quiet"] = True
    # verbose デバッグ行を出さない
    trial["verbose"] = False
    # 警告もラッパー側 WARNING に集約するため抑止する
    trial["no_warnings"] = True
    # ストリーム解決では失敗を握りつぶさず例外で検知する
    if resolve_stream:
        # ignoreerrors を無効化して None 返却を防ぐ
        trial["ignoreerrors"] = False
        # フラット展開を無効化して実 URL を得る
        trial["extract_flat"] = False
    # Provider設定等を保持したままclientだけを更新する。
    trial = _merge_youtube_extractor_args(trial, clients)
    # クッキー無しモードなら関連キーを除去する
    if not use_cookies:
        # cookiefile を除去する
        trial.pop("cookiefile", None)
        # cookiesfrombrowser を除去する
        trial.pop("cookiesfrombrowser", None)
    # 組み立てた試行オプションを返す
    return trial


def _youtube_extract_attempts(
    *,
    has_cookies: bool,
    cookie_less_first: bool,
    fmt: str,
) -> tuple[list[tuple[str, Optional[list[str]], bool]], list[tuple[str, Optional[list[str]], bool]]]:
    """cookie 無し列と cookie 有り列を分けて返す。"""
    # client 試行順
    client_tries = youtube_extract_client_tries()
    # cookie 無し候補
    cookie_less: list[tuple[str, Optional[list[str]], bool]] = []
    # cookie 有り候補
    cookie_on: list[tuple[str, Optional[list[str]], bool]] = []
    # client ごとに組み合わせを作る
    for clients in client_tries:
        # cookie 無しは常に候補
        cookie_less.append((fmt, clients, False))
        # cookie ファイルが無ければ有り試行は作らない
        if not has_cookies:
            # 次 client へ
            continue
        # mweb + cookie は入れない
        if _is_bad_youtube_combo(clients, True):
            # 次 client へ
            continue
        # cookie 有り候補へ追加する
        cookie_on.append((fmt, clients, True))
    # POT 無しで cookie がある場合は、呼び出し側が cookie 先行を選べる
    if has_cookies and not cookie_less_first:
        # cookie 有りを先に返す用途向けに順序だけ入れ替える材料を返す
        return cookie_on, cookie_less
    # 通常は cookie 無し列、cookie 有り列の順
    return cookie_less, cookie_on


def _extract_with_fallbacks(opts: dict, url: str, *, download: bool, resolve_stream: bool = False):
    """
    yt-dlp で情報抽出する。
    YouTube SABR 等で「Requested format is not available」になる場合に備え、
    format / player_client / cookie の組み合わせで再試行する。
    """
    # DRM 既知サイトは再試行しても無意味なので即時拒否する
    if is_known_drm_url(url):
        # ユーザー向け例外を送出する
        _raise_unsupported_media(url)
    # 最後に発生した例外を保持する
    last_error: Optional[BaseException] = None
    # 元オプションにクッキー指定があるか判定する
    has_cookies = ("cookiefile" in opts) or ("cookiesfrombrowser" in opts)
    # YouTube 以外は player_client を触らず、cookie 有無だけ従来順で試す
    youtube_url = is_youtube_media_url(url) or str(url).lower().startswith("ytsearch")
    # ニコニコ / SoundCloud 等は YouTube SABR 経路に入れない
    if not youtube_url:
        # cookie 有り指定なら有り→無し、無ければ無しのみ
        non_yt_cookie_modes = [True, False] if has_cookies else [False]
        # 各 cookie モードを試す
        for use_cookies in non_yt_cookie_modes:
            # 試行オプション
            trial = opts.copy()
            # cookie 無しなら関連キーを外す
            if not use_cookies:
                # cookiefile を外す
                trial.pop("cookiefile", None)
                # browser cookie も外す
                trial.pop("cookiesfrombrowser", None)
            try:
                # 単発抽出
                info, used_opts, cookiejar = _extract_once(
                    trial, url, download=download
                )
                # 従来判定で成功なら返す
                if info and _entry_has_playable_url(
                    info, require_selected_audio=False
                ):
                    # 非 YouTube 成功
                    return info, used_opts, cookiejar
                # フラット結果は entries / id があればメタデータ成功
                if info and (
                    info.get("entries") or info.get("id") or info.get("title")
                ):
                    # メタデータ取得としては成功
                    return info, used_opts, cookiejar
            except Exception as e:
                # 永続失敗はユーザー向け例外へ
                if _is_non_retryable_extractor_error(e):
                    # 変換して送出
                    _raise_unsupported_media(url, e)
                # 例外を保持して次の cookie モードへ
                last_error = e
                # 次へ
                continue
        # 例外があれば再送出
        if last_error is not None:
            # 呼び出し元へ渡す
            raise last_error
        # 結果が空なら従来どおり None
        return None, opts, None
    # PO Token provider の有無（cookie フォールバック条件に使う）
    pot_active = bool(_bgutil_provider_base_url)
    # SABR 回避のため、YouTube は常に cookie 無しを先に試す
    cookie_less_first = True
    # フォールバック開始時に cookie 有無を1回だけ明示する
    if not has_cookies:
        logger.warning(
            "yt-dlp extract starting without cookiefile "
            "(all attempts will be cookies=False). url=%s",
            url,
        )
    else:
        logger.info(
            "yt-dlp extract starting with cookiefile=%s url=%s",
            opts.get("cookiefile"),
            url,
        )
    # format は音声優先の先頭候補だけを使い、試行数を抑える
    primary_fmt = opts.get("format") or _FORMAT_TRIES[0]
    # cookie 無し列と cookie 有り列
    first_wave, second_wave = _youtube_extract_attempts(
        has_cookies=has_cookies,
        cookie_less_first=cookie_less_first,
        fmt=primary_fmt,
    )
    # 実行する試行列。最初は first_wave だけ
    pending: list[tuple[str, Optional[list[str]], bool]] = list(first_wave)
    # cookie フォールバックを既に足したか
    cookie_wave_added = False
    # POT が無く cookie がある場合、first_wave が cookie 有りになる
    if has_cookies and not cookie_less_first:
        # この場合 second_wave は cookie 無しなので、失敗時に足す
        cookie_wave_added = True
    # 試行済みキーを記録して重複実行を避ける
    seen: set[tuple] = set()
    # 試行回数
    attempts_done = 0
    # 1行サマリ用
    attempt_summaries: list[str] = []
    # cookie フォールバックが必要になったか
    need_cookie_fallback = has_cookies and not cookie_less_first
    # 各候補を順に試す
    while pending:
        # 上限に達したら打ち切る
        if attempts_done >= _EXTRACT_MAX_ATTEMPTS:
            # 打ち切りを残す
            logger.warning(
                "yt-dlp extract hit attempt cap (%s) for %s",
                _EXTRACT_MAX_ATTEMPTS,
                url,
            )
            # ループ終了
            break
        # 先頭候補を取り出す
        fmt, clients, use_cookies = pending.pop(0)
        # 重複キーを作る
        key = (fmt, tuple(clients) if clients else None, use_cookies)
        # 既に試していればスキップする
        if key in seen:
            # 次へ進む
            continue
        # 試行済みに登録する
        seen.add(key)
        # 試行回数を進める
        attempts_done += 1
        # 試行オプションを組み立てる
        trial = _prepare_extract_trial(
            opts,
            fmt=fmt,
            clients=clients,
            use_cookies=use_cookies,
            resolve_stream=resolve_stream,
        )
        try:
            # 単発抽出を実行する
            info, used_opts, cookiejar = _extract_once(trial, url, download=download)
            # YouTube は formats がある詳細結果なら選択音声 URL を必須にする
            require_audio = bool(
                resolve_stream or _info_has_format_list(info)
            )
            # フラットのプレイリスト展開は従来判定を残す
            if info and info.get("_type") == "playlist" and not resolve_stream:
                # プレイリスト索引は音声 URL を要求しない
                require_audio = False
            # 再生可能な URL が取れたか判定する
            if _entry_has_playable_url(info, require_selected_audio=require_audio):
                # 選択 format の要約（署名 URL は含めない）
                fields = _selected_format_log_fields(info)
                # 成功した組み合わせを INFO ログへ残す
                logger.info(
                    "yt-dlp extract OK: format=%s clients=%s cookies=%s "
                    "selected=%s acodec=%s vcodec=%s protocol=%s "
                    "audio_url=%s pipe_format=%s url=%s",
                    fmt,
                    clients or "default",
                    use_cookies,
                    fields.get("format_id"),
                    fields.get("acodec"),
                    fields.get("vcodec"),
                    fields.get("protocol"),
                    fields.get("audio_url"),
                    fields.get("pipe_format"),
                    url,
                )
                # 試行サマリも1行で残す
                attempt_summaries.append(
                    f"{clients or 'default'}|cookies={use_cookies}|ok"
                )
                logger.info(
                    "yt-dlp extract attempts: %s",
                    "; ".join(attempt_summaries),
                )
                # 成功結果を返す
                return info, used_opts, cookiejar
            # URL が無い場合は警告して次候補へ進む
            logger.warning(
                "yt-dlp returned no playable audio URL "
                "(format=%s clients=%s cookies=%s); trying next",
                fmt,
                clients or "default",
                use_cookies,
            )
            # サマリへ音声 URL 無しを残す
            attempt_summaries.append(
                f"{clients or 'default'}|cookies={use_cookies}|no-audio-url"
            )
        # 抽出失敗を捕捉して次の候補へ進む
        except Exception as e:
            # DRM / 非対応 / 動画利用不可は再試行しても同じ結果なので即時打ち切る
            if _is_non_retryable_extractor_error(e):
                # 1回分だけ警告ログを残す
                logger.warning("yt-dlp non-retryable extract error for %s: %s", url, e)
                # ユーザー向け例外へ変換して送出する
                _raise_unsupported_media(url, e)
            # 例外を保持する
            last_error = e
            # ログイン / bot / 年齢制限なら cookie フォールバックを許可する
            if has_cookies and _needs_cookie_fallback(e):
                # cookie 有り試行へ進む根拠にする
                need_cookie_fallback = True
            # 失敗内容を警告ログへ残す（スタックは出さない）
            logger.warning(
                "yt-dlp extract failed (format=%s clients=%s cookies=%s): %s",
                fmt,
                clients or "default",
                use_cookies,
                e,
            )
            # サマリへエラー種別を残す
            attempt_summaries.append(
                f"{clients or 'default'}|cookies={use_cookies}|{type(e).__name__}"
            )
        # cookie 無し波が尽きたら、条件を満たすときだけ cookie 波を足す
        if (
            not pending
            and not cookie_wave_added
            and second_wave
            and (need_cookie_fallback or not pot_active)
        ):
            # cookie 有り候補を後ろへ足す
            pending.extend(second_wave)
            # 二重追加を防ぐ
            cookie_wave_added = True
    # 失敗時も試行サマリを残す
    if attempt_summaries:
        # 1行サマリ
        logger.warning(
            "yt-dlp extract attempts: %s",
            "; ".join(attempt_summaries),
        )
    # 全候補失敗時、最後の例外があれば再送出する
    if last_error is not None:
        # 最終失敗のみ ERROR で残す
        logger.error("yt-dlp extract exhausted all fallbacks for %s: %s", url, last_error)
        # 呼び出し元へ例外を伝播する
        raise last_error
    # 例外も結果も無い場合は None を返す
    return None, opts, None


# 後方互換エイリアス（旧名で呼ばれてもフォールバック抽出へ委譲する）
def _extract_with_cookie_fallback(opts: dict, url: str, *, download: bool):
    """旧 API 名。内部では format/client フォールバック付き抽出を使う。"""
    # 共通フォールバック抽出へ委譲する
    return _extract_with_fallbacks(opts, url, download=download, resolve_stream=False)


COMMON_YTDL_OPTS: dict = {
    # 音声優先。SABR で bestaudio 単体が空になることがあるため * 付き + best へフォールバック
    "format": "bestaudio*/best*",
    # プレイリストURLが指定された場合も中身を展開して処理する
    "noplaylist": False,
    # プレイリストの高速なインデックス取得を行うためのフラット展開設定
    "extract_flat": "in_playlist",
    # 通常運用では冗長ログを抑える（フォールバック失敗はラッパー側で集約）
    "quiet": True,
    # 警告はラッパー WARNING に寄せる
    "no_warnings": True,
    # verbose デバッグは既定では出さない
    "verbose": False,
    # ログの出力先を定義した logger オブジェクトに設定する
    "logger": logger,
    # URLでない文字列が入力された場合はYouTube検索を実行する
    "default_search": "ytsearch",
    # IPv4およびIPv6を自動で選択してバインドするIPアドレス
    "source_address": "0.0.0.0",
    # 抽出後にオーディオメタデータを自動でファイルへ埋め込むポストプロセッサ設定
    "postprocessors": [{"key": "FFmpegMetadata"}],
    # リクエスト間のスリープ時間を設定し、YouTube側からの接続制限を回避する
    "sleep_interval_requests": 1,
    # 基本スリープ時間（秒）
    "sleep_interval": 1,
    # 最大スリープ時間（秒）
    "max_sleep_interval": 5,
    # プレイリストの一部にアクセスエラーがあっても処理を中断しない
    "ignoreerrors": True,
    # 音声ファイル全体のダウンロードはスキップし、ストリームURLのみを取得する
    "skip_download": True,
    # 検索経路と同じソケットタイムアウト
    "socket_timeout": 20,
    # プレイリスト展開を必要時にオンデマンドで読み込む設定
    "lazy_playlist": True,
    # YouTube: player_client は未指定にし、yt-dlp 側の現行 default セットを使う。
    "extractor_args": {
        "youtube": {
            "player_js_variant": ["tv"],
        }
    },
    # YouTube JS チャレンジ解決用ランタイム（deno 優先、無ければ node）
    "js_runtimes": _detect_js_runtimes(),
    # pip の yt-dlp-ejs が無い/古い場合に GitHub から EJS スクリプト取得を許可する
    "remote_components": ["ejs:github"],
}

# --- ヘルパー関数 ---
def retain_nico_cache_file(path: Optional[str]) -> None:
    """再生・キュー投入時にニコニコキャッシュの参照を増やす。"""
    # 空は無視
    if not path:
        # 何もしない
        return
    try:
        # 正規化
        key = str(Path(path).resolve())
    except OSError:
        # 解決できないパス
        key = str(path)
    # cache 配下だけ数える
    try:
        # CACHE_DIR 配下か
        Path(key).resolve().relative_to(CACHE_DIR.resolve())
    except Exception:
        # 対象外
        return
    # 参照加算
    _NICO_CACHE_REFS[key] = int(_NICO_CACHE_REFS.get(key, 0)) + 1


def release_nico_cache_file(path: Optional[str]) -> None:
    """再生終了時に参照を減らし、0 ならファイルを消す。"""
    # 空は無視
    if not path:
        # 何もしない
        return
    try:
        # 正規化
        key = str(Path(path).resolve())
    except OSError:
        # 解決失敗
        key = str(path)
    # 参照
    current = int(_NICO_CACHE_REFS.get(key, 0))
    # 減算
    if current <= 1:
        # 最後の参照
        _NICO_CACHE_REFS.pop(key, None)
        try:
            # ファイル削除
            Path(key).unlink(missing_ok=True)
        except OSError as exc:
            # Windows のロック等
            logger.debug("Failed to delete nico cache %s: %s", key, exc)
    else:
        # まだ使われている
        _NICO_CACHE_REFS[key] = current - 1
    # 容量超過なら古い未参照を消す
    janitor_nico_cache()


def janitor_nico_cache(keep_paths: Optional[set] = None) -> None:
    """未参照かつ容量超過のニコニコキャッシュを古い順に消す。"""
    # キュー残などの保護パス
    protected = set()
    # 呼び出し側指定
    if keep_paths:
        for item in keep_paths:
            try:
                protected.add(str(Path(str(item)).resolve()))
            except OSError:
                protected.add(str(item))
    # cache が無ければ終わり
    if not CACHE_DIR.exists():
        # 未作成
        return
    # ファイル一覧
    files = []
    # 合計
    total = 0
    try:
        # 直下のみ
        for child in CACHE_DIR.iterdir():
            # ファイル以外
            if not child.is_file():
                # 次へ
                continue
            try:
                # stat
                stat = child.stat()
            except OSError:
                # 消えた
                continue
            # 加算
            total += int(stat.st_size)
            # 候補
            files.append((stat.st_mtime, child, int(stat.st_size)))
    except OSError:
        # 走査失敗
        return
    # 上限内
    if total <= _NICO_CACHE_MAX_BYTES:
        # 何もしない
        return
    # 古い順
    files.sort(key=lambda item: item[0])
    # 超過分を消す
    for _mtime, child, size in files:
        # まだ超過か
        if total <= _NICO_CACHE_MAX_BYTES:
            # 終了
            break
        try:
            # 正規化キー
            key = str(child.resolve())
        except OSError:
            # 次へ
            continue
        # 使用中は消さない
        if int(_NICO_CACHE_REFS.get(key, 0)) > 0:
            # 残す
            continue
        # キュー残も消さない
        if key in protected:
            continue
        try:
            # 削除
            child.unlink(missing_ok=True)
            # 合計を減らす
            total -= size
        except OSError:
            # 使用中など
            continue


def _is_nico(url_or_query: str) -> bool:
    """ニコニコ動画のURLか判定する"""
    return ("nicovideo.jp" in url_or_query) or ("nico.ms" in url_or_query)


def _usable_nico_cookiefile() -> Optional[str]:
    """中身のある Netscape cookie だけ返す。空ファイルは yt-dlp が拒否する。"""
    try:
        text = NICO_COOKIE_PATH.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        raw = line[len("#HttpOnly_") :] if line.startswith("#HttpOnly_") else line
        if raw and not raw.startswith("#") and raw.count("\t") >= 6:
            return str(NICO_COOKIE_PATH)
    return None


def _build_nico_opts(login: bool, nico_email: Optional[str] = None, nico_password: Optional[str] = None) -> dict:
    """ニコニコ動画用のyt-dlpオプションを構築する"""
    opts = COMMON_YTDL_OPTS.copy()
    opts.update({
        "paths": {"home": str(CACHE_DIR)},  # ダウンロードキャッシュの場所
        "outtmpl": {"default": "%(id)s.%(ext)s"},  # ダウンロード時のファイル名テンプレート
        "extract_flat": False,  # ニコニコ動画の場合は詳細情報を取得したい
        "noplaylist": True,  # ニコニコ動画のプレイリストは特殊なので、ここでは単体として扱うことが多い
        "skip_download": False,  # ニコニコ動画はダウンロードを基本とする (ストリームURLが不安定な場合があるため)
    })
    # 空の nico_cookies.txt を渡すと yt-dlp が検索ごと失敗する
    nico_cookie = _usable_nico_cookiefile()
    if nico_cookie:
        opts["cookiefile"] = nico_cookie
    opts.update({
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "opus",  # DiscordはOpus推奨
                "preferredquality": "0",  # 最高品質 (libopusではビットレート指定になることが多い)
                # "audioquality": "0", # FFmpegExtractAudio の場合
            },
            {"key": "FFmpegMetadata"},
        ],
    })
    if login and nico_email and nico_password:
        opts.update({
            "username": nico_email,
            "password": nico_password,
        })
    return opts


def _inject_local_path_nico(entry: dict, ytdl: Optional[yt_dlp.YoutubeDL] = None):
    """ニコニコ動画ダウンロード後のローカルパスをentryに注入する"""
    if not entry: return
    # yt-dlpがダウンロード後に設定するキーは 'filepath'
    if entry.get('filepath'):
        entry['local_path'] = entry['filepath']
    elif entry.get("requested_downloads"):  # requested_downloads はダウンロード前の情報
        # 実際にダウンロードされたファイルパスを取得する必要がある
        # ここでは、ダウンロードが成功したと仮定してファイル名を構築するが、確実ではない
        # より確実なのは、yt-dlpのダウンロード後の情報を使うこと
        try:
            # yt-dlp.prepare_filename(entry) は entry['ext'] などが必要
            # ダウンロード後のファイルパスは ytdl.prepare_filename よりも
            # 実際に生成されたファイルパスを特定する方が良い
            # ここでは 'id' と 'ext' (通常 'opus') から推測する
            if 'id' in entry and 'acodec' in entry:  # 'opus' など
                entry['local_path'] = str(CACHE_DIR / f"{entry['id']}.{entry['acodec']}")
            elif 'id' in entry and 'ext' in entry:
                entry['local_path'] = str(CACHE_DIR / f"{entry['id']}.{entry['ext']}")

        except Exception as e:
            logger.warning(
                "ニコニコ動画のローカルパス注入に失敗: %s (Entry: %s)",
                e,
                entry.get("id"),
            )
            pass  # 失敗しても処理は続ける


def _entry_to_track(entry: dict, *, is_downloaded_nico: bool = False) -> Track:
    """yt-dlpのentry辞書をTrackオブジェクトに変換する"""
    # 一時ストリームURLの変数を初期化する
    stream_url_val = None
    # ニコニコ動画が既にローカルにダウンロードされているか判定する
    if is_downloaded_nico:
        # ダウンロードされたファイルのローカルパスをストリームURLとして使用する
        stream_url_val = entry.get("local_path")

    # ストリーミング再生（YouTubeなど、またはローカルパス取得失敗時）であるか判定する
    if not stream_url_val:
        # エントリ情報からストリームURL（YouTubeなどのCDNパス）を取得する
        stream_url_val = entry.get("url")

    # タイトルキーが存在しない場合のデフォルト値を設定する
    title = entry.get("title") or "タイトルなし"
    # タイトルが文字列以外（稀に None 以外）でも文字列化する
    if not isinstance(title, str):
        # 強制的に文字列へ変換する
        title = str(title)
    # タイトルがデフォルト値のままであり、かつIDキーが存在するか判定する
    if title == "タイトルなし" and entry.get("id"):
        # IDをタイトル名として代替設定する
        title = f"ID: {entry.get('id')}"

    # Trackデータクラスのインスタンスを生成して返す
    return Track(
        # 元の動画ページURLを取得して設定する
        url=entry.get("webpage_url") or entry.get("original_url") or entry.get("url", "不明なURL"),
        # フォーマットしたタイトル文字列を設定する
        title=title,
        # 再生時間を整数型にキャストして設定する（無い場合は0）
        duration=int(entry.get("duration") or 0),
        # サムネイル画像のURLを設定する
        thumbnail=entry.get("thumbnail"),
        # 再生用のストリームURL（ローカルパスまたはCDNパス）を設定する
        stream_url=stream_url_val,
        # 検索元のクエリを設定する
        original_query=entry.get("original_query"),
        # アップローダー、チャンネル、またはアップローダーIDを設定する
        uploader=entry.get("uploader") or entry.get("channel") or entry.get("uploader_id"),
        # チャンネル／アップローダーページURLを設定する
        uploader_url=entry.get("uploader_url") or entry.get("channel_url"),
        # 接続に必要なHTTPヘッダー情報を設定する
        http_headers=entry.get("http_headers")
    )


async def _run_music_extract_job(func, *, timeout: float, flag: YtdlpAbortFlag):
    """抽出セマフォを取り、タイムアウト後もスレッド完了まで待つ。"""
    # 同時抽出数を制限する
    async with _get_extract_semaphore():
        # wait_for 単体は使わない
        return await run_ytdlp_job(func, timeout=timeout, flag=flag)


async def ensure_stream(track: Track, ytdl_opts_override: Optional[dict] = None) -> Track:
    """
    Trackオブジェクトのstream_urlを検証・更新する (主にYouTubeなどの時間経過で無効になるURL用)。
    ローカルファイルやニコニコのダウンロード済みファイルは対象外。
    """
    # トラックURLが空であるか、または検索クエリのプレフィックスから始まるか判定する
    if not track.url or track.url.startswith("ytsearch:"):
        # 解決不可能であるため、受け取ったオブジェクトをそのまま返す
        return track
    # ストリームURLが有効であり、かつローカルに存在する実ファイルか判定する
    if track.stream_url and Path(track.stream_url).is_file():
        # 再検証は不要であるため、そのままオブジェクトを返す
        return track
    # ニコニコ動画のURLであり、かつローカルファイルが存在するか判定する
    if _is_nico(track.url) and track.stream_url and Path(track.stream_url).exists():
        # 再取得は不要であるため、そのままオブジェクトを返す
        return track

    # 現在稼働中の非同期イベントループを取得する
    loop = asyncio.get_running_loop()
    # 呼び出し元が指定したオーバーライド設定または共通のyt-dlpオプションのコピーを作成する
    opts_for_ensure = (ytdl_opts_override or COMMON_YTDL_OPTS).copy()
    # YouTube クッキーを解決してオプションへ注入する
    _apply_youtube_cookie(opts_for_ensure)
    # 単一の動画情報のみを正確に取得するためのパラメータで辞書を更新する
    opts_for_ensure.update({
        # プレイリスト展開を無効化する
        "noplaylist": True,
        # 詳細なストリームURLおよびヘッダーを得るためにフラット展開を無効化する
        "extract_flat": False,
        # 動画のダウンロードは行わない
        "skip_download": True,
    })
    # 中断フラグ
    ensure_flag = YtdlpAbortFlag()
    # hook を付ける
    opts_for_ensure = attach_abort_hook(opts_for_ensure, ensure_flag)

    # yt-dlp をスレッド上で同期実行してストリーム情報とヘッダーを取得するローカル関数を定義する
    def _run_extract_single_info():
        # format / player_client / cookie フォールバック付きでメタデータを抽出する
        info, used_opts, _cookiejar = _extract_with_fallbacks(
            opts_for_ensure, track.url, download=False, resolve_stream=True
        )

        # 抽出した情報（info）が None であるか判定する
        # ignoreerrors=True の設定により、情報抽出失敗時に例外ではなく None が返されるため、
        # 後続の get メソッド呼び出しで AttributeError が発生するのを防ぐ目的
        if info is None:
            # 取得失敗を示す RuntimeError を明示的に送出する
            raise RuntimeError(f"ストリーム情報の抽出に失敗しました（動画が非公開、または無効なフォーマットです）。URL: {track.url}")
        # 抽出結果がプレイリスト形式か判定し、プレイリストの場合は最初のエントリ、それ以外はinfo自体を選択する
        # _type が playlist であり、かつ entries リストが存在する場合のみ最初のエントリを対象とする
        entry_to_use = info.get("entries")[0] if info.get("_type") == "playlist" and info.get("entries") else info
        # 選択したエントリ（entry_to_use）が None であるか判定する
        # プレイリストが空の場合などに、後続の Track オブジェクト変換でエラーになるのを防ぐ目的
        if entry_to_use is None:
            # エントリが取得できないことを示す RuntimeError を明示的に送出する
            raise RuntimeError(f"プレイリスト内の有効な動画エントリが見つかりませんでした。URL: {track.url}")

        # 抽出したメタデータから一時的なTrackオブジェクトを構築する
        temp_track = _entry_to_track(entry_to_use, is_downloaded_nico=False)
        # 実際に選択されたformat IDをCLIへ引き継ぐ。
        used_format = _selected_format_spec(
            entry_to_use,
            used_opts.get("format"),
        )
        # 選択された音声フォーマットの実 URL を取る
        audio_url = _selected_audio_url(entry_to_use)
        # YouTube で音声 URL が無い結果は stream_url として確定しない
        if is_youtube_media_url(track.url) and not audio_url:
            # pipe_format が無く音声 URL も無い場合は抽出失敗
            raise RuntimeError(
                f"音声ストリームURLを取得できませんでした（SABR 等で URL 欠落）。URL: {track.url}"
            )
        # 音声 URL があればそれを stream_url にする（storyboard URL を載せない）
        resolved_stream_url = audio_url or temp_track.stream_url
        # 実際に成功した player_client 列を extractor_args から取り出す
        used_clients = ((used_opts.get("extractor_args") or {}).get("youtube") or {}).get("player_client")
        # クッキーを使った抽出だったかどうかを判定する
        used_cookies = ("cookiefile" in used_opts) or ("cookiesfrombrowser" in used_opts)
        # 再生に必要なストリームURL、メタデータ、再生時間、パイプ用ヒントをタプルで返す
        return (
            resolved_stream_url,
            temp_track.http_headers,
            temp_track.thumbnail,
            temp_track.uploader,
            temp_track.uploader_url,
            temp_track.duration,
            used_format,
            used_clients,
            used_cookies,
        )

    try:
        # 同期実行のyt-dlp抽出処理を非同期イベントループのバックグラウンドスレッドプールで実行する
        (
            new_stream_url,
            new_http_headers,
            new_thumbnail,
            new_uploader,
            new_uploader_url,
            new_duration,
            new_pipe_format,
            new_pipe_clients,
            new_pipe_use_cookies,
        ) = await _run_music_extract_job(
            _run_extract_single_info,
            timeout=_ENSURE_STREAM_DEADLINE_SEC,
            flag=ensure_flag,
        )
        # 取得した新しいストリームURLが有効か判定する
        if new_stream_url:
            # トラックオブジェクトのストリームURLを最新のものに更新する
            track.stream_url = new_stream_url
            # トラックオブジェクトのHTTPヘッダー情報を最新のものに更新する
            track.http_headers = new_http_headers
            # トラックオブジェクトのサムネイル画像を更新する
            track.thumbnail = new_thumbnail
            # トラックオブジェクトのアップローダー情報を更新する
            track.uploader = new_uploader
            # チャンネルURLも更新する
            track.uploader_url = new_uploader_url
            # 再取得したメタデータの再生時間を反映してシーク判定を正確にする
            track.duration = new_duration
            # 成功した format 指定をパイプ再生用ヒントとして記録する
            track.pipe_format = new_pipe_format
            # 成功した player_client 列をヒントとして記録する（list へ複製）
            track.pipe_player_clients = list(new_pipe_clients) if new_pipe_clients else None
            # クッキー使用有無をヒントとして記録する
            track.pipe_use_cookies = new_pipe_use_cookies
        else:
            # 取得失敗時は警告ログに再生対象を記録する
            logger.warning(
                "ストリームURLの再取得に失敗: %s (URL: %s)",
                track.title,
                track.url,
            )
            # 実行時エラーを送出して呼び出し元に通知する
            raise RuntimeError(f"ストリームURLの再取得に失敗: {track.title}")

    # yt-dlpモジュール内の例外を捕捉した場合のハンドリング
    except UnsupportedMediaError:
        # DRM / 非対応は呼び出し元で専用メッセージを出すため再送出する
        raise
    except DownloadError as e:
        # 永続失敗は UnsupportedMediaError へ寄せる
        if _is_non_retryable_extractor_error(e):
            # ユーザー向け例外へ変換する
            _raise_unsupported_media(track.url, e)
        # 一時的失敗の旨を警告ログへ残す
        logger.warning("ストリーム解決中に DownloadError: %s (Track: %s)", e, track.title)
        # 例外をラップして RuntimeError を送出する
        raise RuntimeError(f"ストリーム解決エラー: {e}") from e
    except ExtractorError as e:
        # DRM 文言が含まれる場合は再試行不要の例外へ変換する
        if _is_non_retryable_extractor_error(e):
            # ユーザー向け例外へ変換する
            _raise_unsupported_media(track.url, e)
        # エラーの旨を警告ログへ残す
        logger.warning("ストリーム解決中に ExtractorError: %s (Track: %s)", e, track.title)
        # 例外をラップしてRuntimeErrorを送出する
        raise RuntimeError(f"ストリーム解決エラー: {e}") from e
    # その他予期せぬ一般例外を捕捉した場合のハンドリング
    except Exception as e:
        # UnsupportedMediaError は上位で処理するため再送出する
        if isinstance(e, UnsupportedMediaError):
            # 呼び出し元へそのまま伝播する
            raise
        # 永続失敗マーカーが DownloadError 以外で来た場合も変換する
        if _is_non_retryable_extractor_error(e):
            # ユーザー向け例外へ変換する
            _raise_unsupported_media(track.url, e)
        # 予期せぬエラーの旨を ERROR で残す
        logger.error("ストリーム解決中に予期せぬエラー: %s (Track: %s)", e, track.title)
        # 例外をラップしてRuntimeErrorを送出する
        raise RuntimeError(f"ストリーム解決中の予期せぬエラー: {e}") from e
    # 更新完了したトラックオブジェクトを返す
    return track


# 検索先。空指定は YouTube。
_SEARCH_SOURCE_ALIASES = {
    "youtube": "youtube",
    "yt": "youtube",
    "niconico": "niconico",
    "nico": "niconico",
    "nicovideo": "niconico",
    "soundcloud": "soundcloud",
    "sc": "soundcloud",
}
# 候補として出す件数
_SEARCH_RESULT_LIMIT = 5
# スキーム無しでも URL とみなすホスト
_DIRECT_MEDIA_HOSTS = ("youtube.com", "youtu.be", "nicovideo.jp", "nico.ms", "soundcloud.com")


def normalize_search_source(value: Optional[str]) -> str:
    """検索先を youtube / niconico / soundcloud に揃える。空は YouTube。"""
    # 未指定は YouTube
    if value is None or not str(value).strip():
        return "youtube"
    # 大小文字と別名を吸収する
    found = _SEARCH_SOURCE_ALIASES.get(str(value).strip().lower())
    # 未知の値は呼び出し側で案内する
    if not found:
        raise ValueError(str(value).strip())
    return found


def split_prefix_play_text(text: str) -> tuple[str, str]:
    """プレフィックスコマンドの残りから検索語とサイトを分ける。末尾がサイト名ならそれを使う。"""
    # 空白を畳む
    raw = " ".join((text or "").split())
    # 空なら YouTube 検索の空クエリ
    if not raw:
        return "", "youtube"
    # 末尾トークンがサイト名か
    head, sep, tail = raw.rpartition(" ")
    if sep and tail.lower() in _SEARCH_SOURCE_ALIASES:
        # 引用符だけ残っている検索語を外す
        query = head.strip()
        if len(query) >= 2 and query[0] == query[-1] and query[0] in "\"'":
            query = query[1:-1].strip()
        return query, _SEARCH_SOURCE_ALIASES[tail.lower()]
    # サイト指定が無ければ全文を YouTube 検索語にする
    query = raw
    if len(query) >= 2 and query[0] == query[-1] and query[0] in "\"'":
        query = query[1:-1].strip()
    return query, "youtube"


def is_direct_media_query(query: str) -> bool:
    """http(s) URL、または既知ホストのパスなら検索ではなく直接再生する。"""
    # 前後空白を除く
    text = (query or "").strip()
    if not text:
        return False
    # scheme:// は URL
    if has_explicit_uri_scheme(text):
        return True
    # www. を外してホストだけ見る
    lowered = text.lower()
    if lowered.startswith("www."):
        lowered = lowered[4:]
    host = lowered.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    return any(host == suffix or host.endswith("." + suffix) for suffix in _DIRECT_MEDIA_HOSTS)


def canonicalize_media_query(query: str) -> str:
    """スキーム無しの既知ホストに https:// を付ける。"""
    text = (query or "").strip()
    if is_direct_media_query(text) and not has_explicit_uri_scheme(text):
        return "https://" + text
    return text


async def extract(
        query: str,
        *,
        shuffle_playlist: bool = False,
        nico_email: Optional[str] = None,
        nico_password: Optional[str] = None,
        max_playlist_items: Optional[int] = 10000,
        single: bool = False,
) -> Union[Track, List[Track], None]:
    """
    与えられたクエリ (URLまたは検索語) から音楽情報を抽出する。
    ニコニコ動画の場合はダウンロードを試み、それ以外はストリームURLを取得する。
    max_playlist_items はプレイリスト展開の上限（playlistend）。呼び出し元 config を渡すこと。
    """
    # 利用者入力の SSRF / 非 http(s) スキームを入口で拒否する
    try:
        # クエリを安全側へ正規化する
        query = assert_user_media_query_safe(query)
    except UnsafeURLError as unsafe_exc:
        # 危険 URL は抽出へ渡さず警告する
        logger.warning("Rejected unsafe music query: %s", unsafe_exc)
        # 呼び出し元は None を「見つからない」と同様に扱う
        return None

    loop = asyncio.get_running_loop()
    is_nico_query = _is_nico(query)

    ytdl_final_opts: dict
    perform_download_for_nico = False

    if is_nico_query:
        # 呼び出し元が渡さなければ config のアカウントを使う
        if not nico_email or not nico_password:
            cfg_email, cfg_password = _configured_niconico_account()
            nico_email = nico_email or cfg_email
            nico_password = nico_password or cfg_password
        # user_session がある間はパスワードログインでセッションを上書きしない
        use_password = bool(nico_email and nico_password) and not _nico_cookie_has_session()
        # ニコニコ動画の場合: ダウンロードを試みる
        ytdl_final_opts = _build_nico_opts(
            login=use_password,
            nico_email=nico_email,
            nico_password=nico_password
        )
        perform_download_for_nico = True
        # ニコニコ動画のプレイリストは特殊なので、extract_flat=False, noplaylist=True で1件ずつ処理する想定
        # もしニコニコのプレイリストURLが渡された場合、yt-dlpは個々の動画情報を取得する
        # ytdl_final_opts["noplaylist"] = False # プレイリストも展開させる
        # ytdl_final_opts["extract_flat"] = "in_playlist" # ただしフラットに
    else:
        # YouTubeやその他のサイト: ストリーミング用情報を取得
        ytdl_final_opts = COMMON_YTDL_OPTS.copy()
        # YouTube クッキーを解決してオプションへ注入する
        _apply_youtube_cookie(ytdl_final_opts)
        # ストリーミング再生のため、直接のファイル全体のダウンロード処理はスキップする
        ytdl_final_opts["skip_download"] = True
        # プレイリストURLが指定された場合も中身を展開して処理する
        ytdl_final_opts["noplaylist"] = False
        # プレイリストの高速なインデックス取得を行うためのフラット展開設定
        ytdl_final_opts["extract_flat"] = "in_playlist"
        # プレイリストの最大読み込み数が指定されているか判定する
        if max_playlist_items and max_playlist_items > 0:
            # プレイリスト展開の読み込み上限数を設定する
            ytdl_final_opts["playlistend"] = max_playlist_items
        # 検索候補から選んだ1本はプレイリストへ展開しない
        if single:
            ytdl_final_opts["noplaylist"] = True
            ytdl_final_opts["extract_flat"] = False

    extracted_info: Optional[dict] = None
    # 抽出中断フラグ
    extract_flag = YtdlpAbortFlag()
    # hook を付ける
    ytdl_final_opts = attach_abort_hook(ytdl_final_opts, extract_flag)

    def _run_yt_dlp_extraction():
        nonlocal extracted_info  # クロージャ内の変数を更新するため
        try:
            # format / client / cookie フォールバック付きで抽出する
            info_result, _used_opts, cookiejar = _extract_with_fallbacks(
                ytdl_final_opts, query, download=perform_download_for_nico, resolve_stream=False
            )

            if perform_download_for_nico and info_result:  # ニコニコ動画ダウンロード後処理
                # パス注入用にダミーの ytdl 参照は不要（関数内で未使用）のため None を渡す
                if info_result.get("entries"):  # プレイリストの場合
                    for entry in info_result["entries"]:
                        if entry: _inject_local_path_nico(entry, None)
                else:  # 単一動画の場合
                    _inject_local_path_nico(info_result, None)

                # ニコニコ動画のクッキー保存 (ログイン成功時など)
                if cookiejar is not None:
                    try:
                        cookiejar.save(str(NICO_COOKIE_PATH), ignore_discard=True, ignore_expires=True)
                    except Exception as e_cookie:
                        logger.warning("ニコニコ動画のクッキー保存に失敗: %s", e_cookie)

            extracted_info = info_result  # 抽出結果を保存
        except UnsupportedMediaError:
            # DRM / 非対応は呼び出し元でユーザー向けメッセージを出すため再送出する
            raise
        except DownloadError as e_dl:
            # 永続失敗は UnsupportedMediaError へ寄せる
            if _is_non_retryable_extractor_error(e_dl):
                # ユーザー向け例外へ変換する
                _raise_unsupported_media(query, e_dl)
            # 一時的失敗は短い警告のみ
            logger.warning("情報抽出失敗 (DownloadError): %s (Query: %s)", e_dl, query)
            # extracted_info は None のまま
        except ExtractorError as e_ext:  # yt-dlpが処理できないURLや検索結果なしなど
            # DRM 文言が含まれる場合は再試行不要の例外へ変換する
            if _is_non_retryable_extractor_error(e_ext):
                # ユーザー向け例外へ変換する
                _raise_unsupported_media(query, e_ext)
            logger.warning("情報抽出失敗 (ExtractorError): %s (Query: %s)", e_ext, query)
            # extracted_info は None のまま
        except Exception as e_gen:  # その他の予期せぬyt-dlpエラー
            # DRM 系は既に UnsupportedMediaError へ変換済みの可能性がある
            if isinstance(e_gen, UnsupportedMediaError):
                # 呼び出し元へそのまま伝播する
                raise
            # 永続失敗マーカーがあれば変換する
            if _is_non_retryable_extractor_error(e_gen):
                # ユーザー向け例外へ変換する
                _raise_unsupported_media(query, e_gen)
            # フォールバック後も失敗した場合はエラーログを記録する
            logger.error("yt-dlp実行中に予期せぬエラー: %s (Query: %s)", e_gen, query)

    await _run_music_extract_job(
        _run_yt_dlp_extraction,
        timeout=_EXTRACT_DEADLINE_SEC,
        flag=extract_flag,
    )

    if not extracted_info:  # 情報抽出に失敗した場合
        return None

    # Generic 抽出器は任意 URL への到達経路になるため拒否する
    extractor_key = str(
        extracted_info.get("extractor_key")
        or extracted_info.get("ie_key")
        or extracted_info.get("extractor")
        or ""
    ).strip()
    # Generic / GenericOpenGraph を拒否する
    if extractor_key in ("Generic", "GenericOpenGraph"):
        # 危険な汎用抽出を止める
        logger.warning("Rejected generic extractor for query: %s", query)
        # 見つからない扱い
        return None

    # 抽出後 URL（webpage / formats 等）を再検証する
    try:
        # info 内の http(s) をすべて検査する
        assert_info_urls_safe(extracted_info)
    except UnsafeURLError as unsafe_exc:
        # 抽出後に内部向け URL が出た場合は破棄する
        logger.warning("Rejected unsafe extracted media URLs: %s", unsafe_exc)
        # 見つからない扱い
        return None

    # 結果をTrackオブジェクトに変換
    tracks: List[Track] = []
    if "entries" in extracted_info and extracted_info["entries"]:  # プレイリストの場合
        valid_entries = [entry for entry in extracted_info["entries"] if entry]  # Noneエントリを除外
        for entry_data in valid_entries:
            entry_data["original_query"] = query  # 元のクエリ情報を付加
            tracks.append(_entry_to_track(entry_data, is_downloaded_nico=perform_download_for_nico))

        if shuffle_playlist and tracks:
            random.shuffle(tracks)
        return tracks if tracks else None  # 空のプレイリストならNone
    elif extracted_info:  # 単一の動画/曲の場合
        extracted_info["original_query"] = query
        single_track = _entry_to_track(extracted_info, is_downloaded_nico=perform_download_for_nico)
        return single_track

    return None  # 何も見つからなかった場合


def _search_prefix(source: str) -> str:
    """yt-dlp の検索プレフィックス。"""
    if source == "niconico":
        return "nicosearch"
    if source == "soundcloud":
        return "scsearch"
    return "ytsearch"


def _host_matches(url: str, suffixes: tuple[str, ...]) -> bool:
    """URL のホストが指定サフィックスか。"""
    try:
        host = url.split("/", 3)[2].lower().split(":")[0]
    except IndexError:
        return False
    if host.startswith("www."):
        host = host[4:]
    return any(host == suffix or host.endswith("." + suffix) for suffix in suffixes)


def _candidate_page_url(entry: dict, source: str) -> Optional[str]:
    """検索エントリから再生に渡せるページ URL を作る。配信 CDN は使わない。"""
    # サイトごとの許可ホスト
    if source == "niconico":
        suffixes = ("nicovideo.jp", "nico.ms")
    elif source == "soundcloud":
        suffixes = ("soundcloud.com",)
    else:
        suffixes = ("youtube.com", "youtu.be")
    # ページ URL を優先する
    for key in ("webpage_url", "original_url", "url"):
        raw = entry.get(key)
        if isinstance(raw, str) and raw.startswith("https://") and _host_matches(raw, suffixes):
            # googlevideo 等のメディア URL はホストフィルタで落ちる
            return raw.split("#", 1)[0]
    # ID からページを組み立てる
    video_id = entry.get("id")
    if not isinstance(video_id, str) or not video_id or any(ch in video_id for ch in "/?&# "):
        return None
    if source == "niconico":
        return f"https://www.nicovideo.jp/watch/{video_id}"
    if source == "youtube":
        return f"https://www.youtube.com/watch?v={video_id}"
    return None


def _candidate_thumbnail(entry: dict) -> Optional[str]:
    """サムネイル URL。辞書形式は捨てる。"""
    thumb = entry.get("thumbnail")
    if isinstance(thumb, str) and thumb.startswith("https://"):
        return thumb
    thumbs = entry.get("thumbnails")
    if isinstance(thumbs, list):
        for item in thumbs:
            if isinstance(item, dict):
                url = item.get("url")
                if isinstance(url, str) and url.startswith("https://"):
                    return url
    return None


def _track_from_search_entry(entry: dict, source: str, query: str) -> Optional[Track]:
    """フラット検索結果を、まだ再生 URL を持たない Track にする。"""
    page = _candidate_page_url(entry, source)
    if not page:
        return None
    try:
        # 内部向け URL は候補に出さない
        page = assert_safe_http_url(page, resolve_dns=False)
    except UnsafeURLError:
        return None
    title = entry.get("title") or entry.get("id") or "Untitled"
    if not isinstance(title, str):
        title = str(title)
    title = " ".join(title.split())
    if len(title) > 120:
        title = title[:117] + "..."
    try:
        duration = int(entry.get("duration") or 0)
    except (TypeError, ValueError):
        duration = 0
    uploader = entry.get("uploader") or entry.get("channel") or entry.get("uploader_id")
    if uploader is not None and not isinstance(uploader, str):
        uploader = str(uploader)
    return Track(
        url=page,
        title=title or "Untitled",
        duration=max(0, duration),
        thumbnail=_candidate_thumbnail(entry),
        stream_url=None,
        original_query=query,
        uploader=uploader,
        uploader_url=entry.get("uploader_url") or entry.get("channel_url"),
    )


def _niconico_user_nickname(user_id: int) -> Optional[str]:
    """公開プロフィールからニックネームだけ取る。説明文は使わない。"""
    import json
    import urllib.request

    req = urllib.request.Request(
        f"https://nvapi.nicovideo.jp/v1/users/{user_id}",
        headers={
            "User-Agent": "ProjectMOMOKA",
            "X-Frontend-Id": "6",
            "X-Frontend-Version": "0",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    user = (payload.get("data") or {}).get("user") if isinstance(payload, dict) else None
    nickname = user.get("nickname") if isinstance(user, dict) else None
    if not isinstance(nickname, str):
        return None
    nickname = " ".join(nickname.split())
    return nickname or None


def _search_niconico_snapshot(query: str, limit: int) -> List[Track]:
    """ニコニコの公開スナップショット検索。HTML 検索は 500 になることがある。"""
    import json
    import urllib.parse
    import urllib.request

    params = urllib.parse.urlencode(
        {
            "q": query,
            "targets": "title,tags",
            "fields": "contentId,title,lengthSeconds,thumbnailUrl,userId",
            "_sort": "-viewCounter",
            "_limit": str(limit),
            "_context": "ProjectMOMOKA",
        }
    )
    req = urllib.request.Request(
        "https://snapshot.search.nicovideo.jp/api/v2/snapshot/video/contents/search?" + params,
        headers={"User-Agent": "ProjectMOMOKA"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []
    # 同じ投稿者は1回だけ引く
    nicknames: dict[int, Optional[str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        raw_user_id = row.get("userId")
        try:
            user_id = int(raw_user_id)
        except (TypeError, ValueError):
            continue
        if user_id <= 0 or user_id in nicknames:
            continue
        try:
            nicknames[user_id] = _niconico_user_nickname(user_id)
        except Exception as exc:
            logger.warning("Niconico user lookup failed for %s: %s", user_id, exc)
            nicknames[user_id] = None
    tracks: List[Track] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        content_id = row.get("contentId")
        if not isinstance(content_id, str) or not re.fullmatch(r"(?:sm|so|nm)\d+", content_id):
            continue
        try:
            user_id = int(row.get("userId"))
        except (TypeError, ValueError):
            user_id = 0
        nickname = nicknames.get(user_id) if user_id > 0 else None
        entry = {
            "id": content_id,
            "title": row.get("title"),
            "duration": row.get("lengthSeconds"),
            "thumbnail": row.get("thumbnailUrl"),
            "webpage_url": f"https://www.nicovideo.jp/watch/{content_id}",
            "uploader": nickname,
            "uploader_url": f"https://www.nicovideo.jp/user/{user_id}" if nickname else None,
        }
        track = _track_from_search_entry(entry, "niconico", query)
        if track is None:
            continue
        tracks.append(track)
        if len(tracks) >= limit:
            break
    return tracks


async def search_candidates(query: str, source: str, *, limit: int = _SEARCH_RESULT_LIMIT) -> List[Track]:
    """タイトル検索の候補を返す。ファイルは落とさない。"""
    # サイト名を正規化する
    source = normalize_search_source(source)
    # 改行を潰して検索文法を壊さない
    text = " ".join((query or "").split())
    if not text:
        return []
    # 長すぎる検索語は切る
    text = text[:200]
    count = max(1, min(int(limit), _SEARCH_RESULT_LIMIT))
    loop = asyncio.get_running_loop()
    if source == "niconico":
        try:
            nico_flag = YtdlpAbortFlag()
            tracks = await _run_music_extract_job(
                lambda: _search_niconico_snapshot(text, count),
                timeout=30.0,
                flag=nico_flag,
            )
        except Exception as exc:
            logger.warning("Niconico search failed: %s", exc)
            return []
        logger.info("Search niconico returned %s candidates", len(tracks))
        return tracks
    # YouTube / SoundCloud はフラット検索でタイトルまで取れる
    opts: dict = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": False,
        "ignoreerrors": True,
        "extract_flat": True,
        "playlistend": count,
        "socket_timeout": 20,
        "source_address": "0.0.0.0",
        "logger": logger,
    }
    if source == "youtube":
        _apply_youtube_cookie(opts)
    search_url = f"{_search_prefix(source)}{count}:{text}"

    def _run() -> Optional[dict]:
        # ダウンロードしない
        info, _used, _jar = _extract_once(opts, search_url, download=False)
        return info if isinstance(info, dict) else None

    try:
        search_flag = YtdlpAbortFlag()
        opts = attach_abort_hook(opts, search_flag)
        info = await _run_music_extract_job(_run, timeout=30.0, flag=search_flag)
    except Exception:
        logger.warning("Search failed (%s)", source, exc_info=True)
        return []
    if not info:
        return []
    raw_entries = info.get("entries")
    entries = list(raw_entries) if raw_entries else []
    tracks: List[Track] = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        track = _track_from_search_entry(entry, source, text)
        if track is None:
            continue
        tracks.append(track)
        if len(tracks) >= count:
            break
    logger.info("Search %s returned %s candidates", source, len(tracks))
    return tracks
