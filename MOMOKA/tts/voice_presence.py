# VC 在室判定（Members Intent 無効時も voice_states を使う）。
from __future__ import annotations

from typing import Iterable, Optional

import discord


def registered_bot_user_ids() -> frozenset[int]:
    """プロセス内にログイン済みの MOMOKA Bot user id を返す。"""
    # 収集先
    ids: set[int] = set()
    try:
        # レジストリは起動後に埋まる
        from MOMOKA.bots.registry import registry
    except Exception:
        # import 失敗時は空集合
        return frozenset()
    # 登録済み Client を走査する
    for bot in registry.all_bots():
        # 未ログインは user が無い
        user = getattr(bot, "user", None)
        # user.id があれば Bot として扱う
        if user is not None and getattr(user, "id", None) is not None:
            # 整数へ揃える
            ids.add(int(user.id))
    # 凍結して返す
    return frozenset(ids)


def voice_channel_has_human(
    channel: Optional[discord.abc.GuildChannel],
    bot_user_id: Optional[int],
    extra_bot_ids: Optional[Iterable[int]] = None,
) -> bool:
    """VC に人間が残っているかを voice_states で判定する。

    ``VoiceChannel.members`` は Members Intent 無効時に未キャッシュ利用者を落とすため使わない。
    自 Bot および同居中の他 MOMOKA Bot は人間に数えない。
    """
    # チャンネルが無ければ人間なし
    if channel is None:
        return False
    # voice_states が無いオブジェクトは判定不能なので安全側で人間あり扱い
    voice_states = getattr(channel, "voice_states", None)
    if not isinstance(voice_states, dict):
        return True
    # 除外する Bot ID
    bot_ids: set[int] = set(registered_bot_user_ids())
    # 呼び出し側の自 Bot ID
    if bot_user_id is not None:
        bot_ids.add(int(bot_user_id))
    # 追加の除外 ID
    if extra_bot_ids is not None:
        for raw_id in extra_bot_ids:
            bot_ids.add(int(raw_id))
    # ギルド（メンバーキャッシュ参照用）
    guild = getattr(channel, "guild", None)
    # voice_states のユーザーを順に見る
    for raw_user_id in voice_states:
        # ID を整数へ揃える
        user_id = int(raw_user_id)
        # 自 Bot / 他 MOMOKA Bot は人間ではない
        if user_id in bot_ids:
            continue
        # キャッシュ上の Member。未キャッシュは人間として残す
        member = guild.get_member(user_id) if guild is not None else None
        # 未キャッシュ、またはボット以外なら人間がいる
        if member is None or not getattr(member, "bot", False):
            return True
    # 人間は見つからなかった
    return False
