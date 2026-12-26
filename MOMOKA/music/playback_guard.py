"""連続 NO audio 失敗時にキュー消費を止める小さな状態ヘルパ。"""

from __future__ import annotations

from typing import Any

# 同一ギルドで止める連続失敗数
NO_AUDIO_HALT_THRESHOLD = 3


def reset_playback_guard(state: Any) -> None:
    """再生成功、またはユーザーの /play 再開時にブレーカーを戻す。"""
    # 連続失敗カウンタを戻す
    state.consecutive_no_audio_failures = 0
    # 停止フラグを下ろす
    state.playback_halted = False


def note_no_audio_failure(state: Any, *, threshold: int = NO_AUDIO_HALT_THRESHOLD) -> bool:
    """NO audio 失敗を数え、閾値に達したら True（キュー消費停止）を返す。"""
    # 連続失敗を1増やす
    current = int(getattr(state, "consecutive_no_audio_failures", 0) or 0) + 1
    # 状態へ書き戻す
    state.consecutive_no_audio_failures = current
    # 閾値未満なら継続
    if current < threshold:
        # まだ止めない
        return False
    # キュー消費を止める
    state.playback_halted = True
    # 呼び出し側が通知と保持を行う
    return True


def queue_consumption_halted(state: Any) -> bool:
    """ブレーカー作動中なら True。"""
    # フラグをそのまま返す
    return bool(getattr(state, "playback_halted", False))
