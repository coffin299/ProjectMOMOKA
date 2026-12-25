# yt-dlp ジョブの中断フラグと、タイムアウト後もスレッド完了まで待つヘルパ。
from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable, Optional, TypeVar

logger = logging.getLogger(__name__)

# 戻り値型
T = TypeVar("T")


class YtdlpAbortFlag:
    """progress hook から参照する中断フラグ。"""

    def __init__(self) -> None:
        # 初期は継続
        self.aborted = False

    def abort(self) -> None:
        # タイムアウト時に立てる
        self.aborted = True

    def hook(self, _status: dict) -> None:
        """yt-dlp progress_hooks 用。中断要求があれば例外で止める。"""
        # フラグが立っていればダウンロードを打ち切る
        if self.aborted:
            # 呼び出し側がタイムアウトとして扱う
            raise RuntimeError("yt-dlp job aborted")


def attach_abort_hook(opts: dict, flag: YtdlpAbortFlag) -> dict:
    """opts に中断 hook を足したコピーを返す。"""
    # 呼び出し側の dict を壊さない
    copied = dict(opts)
    # 既存 hook
    hooks = list(copied.get("progress_hooks") or [])
    # 中断 hook を末尾へ
    hooks.append(flag.hook)
    # 書き戻す
    copied["progress_hooks"] = hooks
    # 返す
    return copied


async def run_ytdlp_job(
    func: Callable[[], T],
    *,
    timeout: float,
    flag: Optional[YtdlpAbortFlag] = None,
) -> T:
    """スレッドで yt-dlp を実行し、タイムアウト時は中断して完了まで待つ。

    wait_for 単体だとスレッド内の yt-dlp / ffmpeg が止まらず、
    セマフォだけ解放されて同時実行数が上限を超える。
    """
    # フラグ未指定なら内部で作る
    abort_flag = flag or YtdlpAbortFlag()
    # ワーカー future
    worker = asyncio.ensure_future(asyncio.to_thread(func))
    try:
        # まずは通常の完了待ち
        return await asyncio.wait_for(asyncio.shield(worker), timeout=timeout)
    except asyncio.TimeoutError:
        # 中断を要求する
        abort_flag.abort()
        # ログ
        logger.warning("yt-dlp job timed out after %.1fs; waiting for worker to stop", timeout)
        try:
            # スレッドが終わるまでセマフォを離さない
            await worker
        except Exception:
            # 中断例外はタイムアウトとして扱う
            pass
        # 呼び出し側へタイムアウトを伝える
        raise
    except asyncio.CancelledError:
        # キャンセルでも中断して完了を待つ
        abort_flag.abort()
        try:
            # 孤児スレッドを残さない
            await worker
        except Exception:
            # 中断例外は無視
            pass
        # キャンセルを伝播
        raise
