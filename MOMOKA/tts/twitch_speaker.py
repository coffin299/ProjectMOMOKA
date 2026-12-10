"""Bounded, per-guild queue for Twitch chat read-aloud."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Awaitable, Callable

import discord

from .twitch_irc import ChatMessage

logger = logging.getLogger(__name__)
_URL = re.compile(r"https?://\S+", re.IGNORECASE)
_CUSTOM_EMOJI = re.compile(r"<a?:[^:]{1,32}:\d+>")
_EMOJI = re.compile("[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF]+")
_SPACE = re.compile(r"\s+")


class TwitchGuildSpeaker:
    """Keeps a capped queue and serializes audio playback for one guild."""

    def __init__(
        self,
        guild_id: int,
        get_voice_client: Callable[[], discord.VoiceClient | None],
        speak: Callable[[str], Awaitable[None]],
        *,
        max_queue: int = 20,
    ) -> None:
        self.guild_id = guild_id
        self.listeners: dict[int, tuple[str, ...]] = {}
        self._get_voice_client = get_voice_client
        self._speak = speak
        self._queue: asyncio.Queue[tuple[int, str]] = asyncio.Queue(maxsize=max_queue)
        self._worker: asyncio.Task | None = None

    @property
    def queue_size(self) -> int:
        return self._queue.qsize()

    @property
    def channels(self) -> frozenset[str]:
        return frozenset(channel for channels in self.listeners.values() for channel in channels)

    def start(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._run(), name=f"twitch-tts-{self.guild_id}")

    def add_listener(self, user_id: int, channels: tuple[str, ...]) -> None:
        self.listeners[user_id] = channels
        self.start()

    def remove_listener(self, user_id: int) -> bool:
        removed = self.listeners.pop(user_id, None) is not None
        if removed:
            self.clear_user(user_id)
        return removed

    def enqueue_announcement(self, text: str) -> None:
        self._enqueue(0, text)

    def handle_chat(self, message: ChatMessage) -> None:
        owner_id = next((user_id for user_id, channels in self.listeners.items()
                         if message.channel in channels), None)
        if owner_id is None:
            return
        text = message.text.strip()
        if not text or text.startswith("!") or text.startswith("\x01"):
            return
        # Strip source chat emotes using Twitch's character ranges before removing emoji.
        ranges: list[tuple[int, int]] = []
        for item in message.tags.get("emotes", "").split("/"):
            _, separator, positions = item.partition(":")
            if not separator:
                continue
            for position in positions.split(","):
                start, dash, end = position.partition("-")
                if dash:
                    try:
                        ranges.append((int(start), int(end) + 1))
                    except ValueError:
                        pass
        for start, end in sorted(ranges, reverse=True):
            if 0 <= start < len(text) and start < end:
                text = text[:start] + " " + text[min(end, len(text)):]
        text = _CUSTOM_EMOJI.sub(" ", text)
        text = _EMOJI.sub(" ", text)
        text = _URL.sub(" URL省略 ", text)
        text = _SPACE.sub(" ", text).strip()
        if len(text) > 80:
            text = text[:80] + "、以下略"
        name = _SPACE.sub(" ", _EMOJI.sub("", message.display_name)).strip() or message.login
        self._enqueue(owner_id, f"{name[:40]}、{text}" if text else name[:40])

    def _enqueue(self, user_id: int, text: str) -> None:
        vc = self._get_voice_client()
        if vc is None or not vc.is_connected():
            return
        try:
            self._queue.put_nowait((user_id, text))
        except asyncio.QueueFull:
            logger.warning("Guild %s Twitch TTS queue full; dropping chat", self.guild_id)

    def clear(self) -> int:
        count = 0
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
                self._queue.task_done()
                count += 1
            except asyncio.QueueEmpty:
                break
        return count

    def clear_user(self, user_id: int) -> int:
        retained: list[tuple[int, str]] = []
        removed = 0
        while not self._queue.empty():
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            self._queue.task_done()
            if item[0] == user_id:
                removed += 1
            else:
                retained.append(item)
        for item in retained:
            self._queue.put_nowait(item)
        return removed

    async def close(self) -> None:
        self.clear()
        task = self._worker
        self._worker = None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.listeners.clear()

    async def _run(self) -> None:
        while True:
            user_id, text = await self._queue.get()
            try:
                vc = self._get_voice_client()
                if vc is None or not vc.is_connected() or vc.is_paused():
                    continue
                await self._speak(text)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Guild %s Twitch chat read-aloud failed", self.guild_id)
            finally:
                # Release the text object promptly after playback and decrement queue accounting.
                text = ""
                self._queue.task_done()
