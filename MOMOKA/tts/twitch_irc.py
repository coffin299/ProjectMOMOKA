"""Twitch chat receiver adapted from coffin299/TwitchChatDiscordIntegration.

Read-only anonymous IRC client with bounded join pacing and reconnect backoff.
"""

from __future__ import annotations

import asyncio
import logging
import random
import ssl
from dataclasses import dataclass
from typing import Callable, Iterable

logger = logging.getLogger(__name__)
_HOST = "irc.chat.twitch.tv"
_PORT = 6697
_MAX_BACKOFF = 60.0
_JOIN_INTERVAL = 0.6
_READ_TIMEOUT = 420.0
_LOGIN_TIMEOUT = 20.0
_TAG_ESCAPES = {":": ";", "s": " ", "\\": "\\", "r": "\r", "n": "\n"}
_LOGIN_FAIL_MARKERS = (
    "login authentication failed",
    "improperly formatted auth",
    "login unsuccessful",
)


@dataclass(frozen=True)
class ChatMessage:
    channel: str
    login: str
    display_name: str
    text: str
    tags: dict[str, str]


def _unescape_tag(value: str) -> str:
    out: list[str] = []
    chars = iter(value)
    for char in chars:
        if char == "\\":
            nxt = next(chars, "")
            out.append(_TAG_ESCAPES.get(nxt, nxt))
        else:
            out.append(char)
    return "".join(out)


def parse_irc_line(line: str) -> tuple[dict[str, str], str, str, list[str]]:
    tags: dict[str, str] = {}
    if line.startswith("@"):
        raw_tags, _, line = line[1:].partition(" ")
        for item in raw_tags.split(";"):
            key, _, value = item.partition("=")
            tags[key] = _unescape_tag(value)
    prefix = ""
    if line.startswith(":"):
        prefix, _, line = line[1:].partition(" ")
    head, separator, trailing = line.partition(" :")
    parts = head.split()
    command = parts[0] if parts else ""
    params = parts[1:]
    if separator:
        params.append(trailing)
    return tags, prefix, command, params


def _notice_is_login_failure(params: list[str]) -> bool:
    text = " ".join(params).lower()
    return any(marker in text for marker in _LOGIN_FAIL_MARKERS)


class TwitchChatClient:
    """Receive selected chat rooms on one TLS IRC connection."""

    def __init__(
        self,
        channels: Iterable[str],
        on_message: Callable[[ChatMessage], None],
    ) -> None:
        self._channels = tuple(dict.fromkeys(c.lower().lstrip("#") for c in channels))
        self._on_message = on_message

    async def run_forever(self) -> None:
        backoff = 1.0
        while True:
            try:
                await self._session()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # 想定外例外でもタスクを死なせず、次の監視周期で復帰できるようにする
                logger.warning("Twitch IRC disconnected: %s; retrying in %.0fs", exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, _MAX_BACKOFF)

    async def _session(self) -> None:
        reader, writer = await asyncio.open_connection(
            _HOST, _PORT, ssl=ssl.create_default_context()
        )

        def send(raw: str) -> None:
            writer.write(f"{raw}\r\n".encode("utf-8"))

        join_task: asyncio.Task | None = None
        try:
            send("CAP REQ :twitch.tv/tags twitch.tv/commands")
            send("PASS SCHMOOPIIE")
            send(f"NICK justinfan{random.randint(10000, 99999)}")
            await writer.drain()
            # 001 Welcome を待ってから JOIN し、未ログイン JOIN 落ちを防ぐ
            await self._wait_for_login(reader, send, writer)
            join_task = asyncio.create_task(self._join_all(send, writer))
            await self._read_loop(reader, send, writer, join_task)
        finally:
            if join_task is not None:
                join_task.cancel()
                await asyncio.gather(join_task, return_exceptions=True)
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    async def _wait_for_login(self, reader, send, writer: asyncio.StreamWriter) -> None:
        while True:
            raw = await asyncio.wait_for(reader.readline(), _LOGIN_TIMEOUT)
            if not raw:
                raise ConnectionError("Twitch IRC closed the connection during login")
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            tags, prefix, command, params = parse_irc_line(line)
            if command == "PING":
                send(f"PONG :{params[-1] if params else 'tmi.twitch.tv'}")
                await writer.drain()
            elif command == "NOTICE" and _notice_is_login_failure(params):
                raise ConnectionError(f"Twitch IRC login failed: {' '.join(params)}")
            elif command == "001":
                logger.info("Twitch IRC login succeeded")
                return
            elif command == "RECONNECT":
                raise ConnectionError("Twitch IRC requested a reconnect during login")

    async def _join_all(self, send, writer: asyncio.StreamWriter) -> None:
        for channel in self._channels:
            send(f"JOIN #{channel}")
            await writer.drain()
            logger.info("Joined Twitch #%s", channel)
            await asyncio.sleep(_JOIN_INTERVAL)

    async def _read_loop(
        self,
        reader,
        send,
        writer: asyncio.StreamWriter,
        join_task: asyncio.Task,
    ) -> None:
        while True:
            if join_task.done() and not join_task.cancelled():
                join_error = join_task.exception()
                if join_error is not None:
                    raise ConnectionError(f"Twitch IRC join failed: {join_error}") from join_error
            raw = await asyncio.wait_for(reader.readline(), _READ_TIMEOUT)
            if not raw:
                raise ConnectionError("Twitch IRC closed the connection")
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            tags, prefix, command, params = parse_irc_line(line)
            if command == "PING":
                send(f"PONG :{params[-1] if params else 'tmi.twitch.tv'}")
                await writer.drain()
            elif command == "RECONNECT":
                logger.info("Twitch IRC requested a reconnect")
                return
            elif command == "NOTICE":
                logger.info("Twitch IRC notice: %s", " ".join(params)[:200])
            elif command == "PRIVMSG" and len(params) >= 2:
                self._dispatch(tags, prefix, params)

    def _dispatch(self, tags: dict[str, str], prefix: str, params: list[str]) -> None:
        login = prefix.split("!", 1)[0].lower()
        text = params[1]
        if text.startswith("\x01ACTION ") and text.endswith("\x01"):
            text = text[len("\x01ACTION "):-1]
        message = ChatMessage(
            channel=params[0].lstrip("#").lower(),
            login=login,
            display_name=tags.get("display-name") or login,
            text=text,
            tags=tags,
        )
        try:
            self._on_message(message)
        except Exception:  # noqa: BLE001
            logger.exception("Twitch chat dispatch failed")
