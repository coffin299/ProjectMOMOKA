"""Check Twitch stream state using the public query used by Twitch's web client.

Adapted from coffin299/TwitchChatDiscordIntegration.
"""

from __future__ import annotations

from typing import Any

import aiohttp

_CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
_URL = "https://gql.twitch.tv/gql"
_QUERY = """
query($logins: [String!]) {
  users(logins: $logins) { login stream { type } }
}
"""
_CHUNK_SIZE = 50


class TwitchLiveError(Exception):
    """Raised when Twitch live-state data is missing or invalid."""


def parse_live_logins(payload: Any) -> set[str]:
    if not isinstance(payload, dict):
        raise TwitchLiveError("Invalid Twitch stream status response")
    data = payload.get("data")
    if payload.get("errors") and not isinstance(data, dict):
        raise TwitchLiveError("Twitch stream status query failed")
    users = data.get("users") if isinstance(data, dict) else None
    if not isinstance(users, list):
        raise TwitchLiveError("Invalid Twitch stream status response")
    return {
        user["login"].lower()
        for user in users
        if isinstance(user, dict)
        and isinstance(user.get("login"), str)
        and isinstance(user.get("stream"), dict)
        and user["stream"].get("type", "live") == "live"
    }


class TwitchLiveChecker:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session = session

    async def live_logins(self, logins: list[str]) -> set[str]:
        live: set[str] = set()
        for start in range(0, len(logins), _CHUNK_SIZE):
            live.update(await self._fetch(logins[start:start + _CHUNK_SIZE]))
        return live

    async def _fetch(self, logins: list[str]) -> set[str]:
        try:
            async with self._session.post(
                _URL,
                json={"query": _QUERY, "variables": {"logins": logins}},
                headers={"Client-ID": _CLIENT_ID,
                         "User-Agent": "TwitchChatDiscordIntegration/MOMOKA"},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as response:
                body = await response.json(content_type=None)
                if response.status != 200:
                    raise TwitchLiveError(f"Twitch returned HTTP {response.status}")
        except TwitchLiveError:
            raise
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise TwitchLiveError(str(exc)) from exc
        return parse_live_logins(body)
