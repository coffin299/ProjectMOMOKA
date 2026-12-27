# Discord Bot HTTP ヘルスチェックの回帰テスト（モック Bot。実 Gateway は使わない）
from __future__ import annotations

import asyncio
import os
import socket
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

# リポジトリルートを import パスへ入れる
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from MOMOKA.utilities.health_check import (  # noqa: E402
    HealthCheckConfig,
    HealthCheckServer,
    attach_health_state,
    create_health_app,
    load_health_check_config,
    start_health_servers,
    stop_health_servers,
)


def _make_bot(
    *,
    bot_id: str = "plana",
    display_name: str = "PLANA",
    ready: bool = False,
    closed: bool = False,
    ws: Any = "unset",
) -> SimpleNamespace:
    """ヘルス判定用の最小 Bot モックを作る。"""
    # フラグを持つ入れ物
    flags = {"ready": ready, "closed": closed}

    def is_ready() -> bool:
        # READY 状態
        return bool(flags["ready"])

    def is_closed() -> bool:
        # close 状態
        return bool(flags["closed"])

    # モック本体
    bot = SimpleNamespace(
        bot_id=bot_id,
        display_name=display_name,
        is_ready=is_ready,
        is_closed=is_closed,
        _flags=flags,
    )
    # ws 未指定なら属性自体を付けない（テスト用）
    if ws != "unset":
        bot.ws = ws
    # 状態を載せる
    attach_health_state(bot)
    return bot


def _mark_healthy(bot: SimpleNamespace) -> None:
    """READY 済みの正常状態へ進める。"""
    # 初期化完了
    bot.health_state.mark_initialized()
    # READY
    bot._flags["ready"] = True
    bot.health_state.mark_gateway_ready()
    # 本番同様に生きた ws を置く
    bot.ws = SimpleNamespace(socket=SimpleNamespace(closed=False))


class HealthCheckConfigTests(unittest.TestCase):
    def test_default_ports_differ_for_plana_and_arona(self) -> None:
        # 環境変数なしで既定ポートが分かれること
        with patch.dict(os.environ, {}, clear=False):
            # 対象キーを消す
            for key in (
                "HEALTH_CHECK_ENABLED",
                "HEALTH_CHECK_HOST",
                "HEALTH_CHECK_PORT",
                "PLANA_HEALTH_CHECK_PORT",
                "ARONA_HEALTH_CHECK_PORT",
            ):
                os.environ.pop(key, None)
            plana = load_health_check_config(_make_bot(bot_id="plana"))
            arona = load_health_check_config(
                _make_bot(bot_id="arona", display_name="ARONA")
            )
        self.assertTrue(plana.enabled)
        self.assertEqual(plana.host, "0.0.0.0")
        self.assertEqual(plana.port, 8080)
        self.assertEqual(arona.port, 8081)
        self.assertNotEqual(plana.port, arona.port)

    def test_shared_port_env_applies_only_to_plana(self) -> None:
        # 共通 PORT を ARONA が拾うと同一プロセスで衝突する
        env = {"HEALTH_CHECK_PORT": "18080"}
        with patch.dict(os.environ, env, clear=False):
            os.environ.pop("PLANA_HEALTH_CHECK_PORT", None)
            os.environ.pop("ARONA_HEALTH_CHECK_PORT", None)
            plana = load_health_check_config(_make_bot(bot_id="plana"))
            arona = load_health_check_config(
                _make_bot(bot_id="arona", display_name="ARONA")
            )
        self.assertEqual(plana.port, 18080)
        self.assertEqual(arona.port, 8081)

    def test_disabled_flag(self) -> None:
        with patch.dict(os.environ, {"HEALTH_CHECK_ENABLED": "false"}, clear=False):
            cfg = load_health_check_config(_make_bot())
        self.assertFalse(cfg.enabled)


class HealthCheckHttpTests(unittest.IsolatedAsyncioTestCase):
    async def _client_for(self, bot: SimpleNamespace) -> TestClient:
        # アプリをテストサーバで起動する
        app = create_health_app(bot, bot.health_state, bot.display_name)
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_before_ready_returns_503(self) -> None:
        # 起動直後・READY 前
        bot = _make_bot(ready=False)
        client = await self._client_for(bot)
        resp = await client.get("/health")
        body = await resp.json()
        self.assertEqual(resp.status, 503)
        self.assertEqual(body, {"status": "down", "service": "PLANA"})

    async def test_after_ready_returns_200(self) -> None:
        bot = _make_bot()
        _mark_healthy(bot)
        client = await self._client_for(bot)
        resp = await client.get("/health")
        body = await resp.json()
        self.assertEqual(resp.status, 200)
        self.assertEqual(body, {"status": "ok", "service": "PLANA"})
        # 内部情報を含まない
        self.assertEqual(set(body.keys()), {"status", "service"})

    async def test_head_is_supported(self) -> None:
        bot = _make_bot()
        _mark_healthy(bot)
        client = await self._client_for(bot)
        resp = await client.head("/health")
        self.assertEqual(resp.status, 200)
        # HEAD は本文なし
        raw = await resp.read()
        self.assertEqual(raw, b"")

    async def test_gateway_disconnect_returns_503_then_resume_200(self) -> None:
        bot = _make_bot()
        _mark_healthy(bot)
        client = await self._client_for(bot)
        # 切断
        bot.health_state.mark_gateway_disconnected()
        bot.ws = None
        down = await client.get("/health")
        self.assertEqual(down.status, 503)
        self.assertEqual((await down.json())["status"], "down")
        # 再接続完了
        bot._flags["ready"] = True
        bot.ws = SimpleNamespace(socket=SimpleNamespace(closed=False))
        bot.health_state.mark_gateway_resumed()
        up = await client.get("/health")
        self.assertEqual(up.status, 200)
        self.assertEqual((await up.json())["status"], "ok")

    async def test_closed_bot_returns_503(self) -> None:
        bot = _make_bot()
        _mark_healthy(bot)
        bot._flags["closed"] = True
        client = await self._client_for(bot)
        resp = await client.get("/health")
        self.assertEqual(resp.status, 503)

    async def test_unknown_path_is_not_exposed(self) -> None:
        bot = _make_bot()
        client = await self._client_for(bot)
        resp = await client.get("/status")
        self.assertEqual(resp.status, 404)


class HealthCheckServerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    def _free_port(self) -> int:
        # OS に空きポートを割り当ててもらう
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
        sock.close()
        return port

    async def test_stop_releases_port(self) -> None:
        bot = _make_bot()
        _mark_healthy(bot)
        port = self._free_port()
        cfg = HealthCheckConfig(
            enabled=True,
            host="127.0.0.1",
            port=port,
            service_name="PLANA",
            bot_id="plana",
        )
        server = HealthCheckServer(bot, cfg)
        started = await server.start()
        self.assertTrue(started)
        # 待受中は接続できる
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.close()
        await writer.wait_closed()
        del reader
        # 停止後は接続できない
        await server.stop()
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)

    async def test_start_failure_is_logged_and_does_not_raise(self) -> None:
        bot = _make_bot()
        port = self._free_port()
        # 同じポートを先に占有する
        occupier = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        occupier.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        occupier.bind(("127.0.0.1", port))
        occupier.listen(1)
        cfg = HealthCheckConfig(
            enabled=True,
            host="127.0.0.1",
            port=port,
            service_name="PLANA",
            bot_id="plana",
        )
        server = HealthCheckServer(bot, cfg)
        try:
            with self.assertLogs("MOMOKA.utilities.health_check", level="ERROR") as captured:
                started = await server.start()
            self.assertFalse(started)
            self.assertTrue(
                any("failed to start" in line for line in captured.output)
            )
        finally:
            occupier.close()
            await server.stop()

    async def test_plana_and_arona_bind_different_ports(self) -> None:
        plana = _make_bot(bot_id="plana", display_name="PLANA")
        arona = _make_bot(bot_id="arona", display_name="ARONA")
        _mark_healthy(plana)
        _mark_healthy(arona)
        plana_port = self._free_port()
        arona_port = self._free_port()
        # 念のため衝突していたら取り直す
        while arona_port == plana_port:
            arona_port = self._free_port()
        servers = []
        try:
            with patch.dict(
                os.environ,
                {
                    "HEALTH_CHECK_ENABLED": "true",
                    "HEALTH_CHECK_HOST": "127.0.0.1",
                    "PLANA_HEALTH_CHECK_PORT": str(plana_port),
                    "ARONA_HEALTH_CHECK_PORT": str(arona_port),
                },
                clear=False,
            ):
                servers = await start_health_servers((plana, arona))
            self.assertTrue(all(server.running for server in servers))
            # 片方を止めてももう片方は残る
            await servers[0].stop()
            self.assertFalse(servers[0].running)
            self.assertTrue(servers[1].running)
            reader, writer = await asyncio.open_connection("127.0.0.1", arona_port)
            writer.close()
            await writer.wait_closed()
            del reader
        finally:
            await stop_health_servers(servers)

    async def test_disabled_server_does_not_bind(self) -> None:
        bot = _make_bot()
        port = self._free_port()
        cfg = HealthCheckConfig(
            enabled=False,
            host="127.0.0.1",
            port=port,
            service_name="PLANA",
            bot_id="plana",
        )
        server = HealthCheckServer(bot, cfg)
        started = await server.start()
        self.assertFalse(started)
        self.assertFalse(server.running)
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)


if __name__ == "__main__":
    unittest.main()
