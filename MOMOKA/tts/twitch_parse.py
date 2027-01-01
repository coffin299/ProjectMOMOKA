# Twitch URL / ログイン名の正規化。
from __future__ import annotations

import re
from urllib.parse import urlparse

# Twitch ログイン名（英数字とアンダースコア、最大 25 文字）
TWITCH_LOGIN = re.compile(r"^[a-z0-9_]{1,25}$", re.IGNORECASE)


def parse_twitch_channels(raw: str) -> tuple[str, ...]:
    """カンマ / 空白区切りの Twitch URL またはログイン名を一意な login 列へする。"""
    # 結果（出現順を保つ）
    channels: list[str] = []
    # カンマ・読点・空白で分割する
    for item in re.split(r"[\s,、]+", raw.strip()):
        # 空要素は飛ばす
        if not item:
            continue
        # 既定はそのままログイン候補
        candidate = item
        # URL 形式ならホストとパスから login を取る
        if "://" in item or item.lower().startswith(("twitch.tv/", "www.twitch.tv/")):
            # スキーム無しは https を補う
            parsed = urlparse(item if "://" in item else "https://" + item)
            # Twitch 以外のホストは拒否する
            if parsed.netloc.lower() not in {"twitch.tv", "www.twitch.tv", "m.twitch.tv"}:
                raise ValueError(f"Twitch URLではありません: {item}")
            # パス先頭セグメントがチャンネル名
            candidate = parsed.path.strip("/").split("/", 1)[0]
        # # と大文字を正規化する
        candidate = candidate.lstrip("#").lower()
        # ログイン名として不正なら拒否する
        if not TWITCH_LOGIN.fullmatch(candidate):
            raise ValueError(f"Twitchチャンネル名が不正です: {item}")
        # 重複は捨てる
        if candidate not in channels:
            channels.append(candidate)
    # 1件も無ければ入力不足
    if not channels:
        raise ValueError("Twitch URLまたはチャンネル名を入力してください")
    # タプルで返す
    return tuple(channels)
