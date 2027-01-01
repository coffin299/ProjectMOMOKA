# Discord Bot HTTP ヘルスチェックの回帰テスト（モック Bot。実 Gateway は使わない）
from __future__ import annotations

import asyncio
import socket
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Optional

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
    describe_health_item,
    load_health_check_config,
    notify_health_startup,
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
    config: Optional[dict] = None,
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
        config=config or {},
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
        # YAML 未設定でも既定ポートが分かれること
        plana = load_health_check_config(_make_bot(bot_id="plana"))
        arona = load_health_check_config(
            _make_bot(bot_id="arona", display_name="ARONA")
        )
        malkuth = load_health_check_config(
            _make_bot(bot_id="malkuth", display_name="MALKUTH")
        )
        self.assertTrue(plana.enabled)
        self.assertEqual(plana.host, "0.0.0.0")
        self.assertEqual(plana.port, 8080)
        self.assertEqual(arona.port, 8081)
        self.assertEqual(malkuth.port, 8082)
        self.assertNotEqual(plana.port, arona.port)
        self.assertNotEqual(arona.port, malkuth.port)

    def test_yaml_ports_are_per_bot(self) -> None:
        cfg = {
            "health_check": {
                "plana": {"port": 18080},
                "arona": {"port": 18081},
                "malkuth": {"port": 18082},
            }
        }
        plana = load_health_check_config(_make_bot(bot_id="plana", config=cfg))
        arona = load_health_check_config(
            _make_bot(bot_id="arona", display_name="ARONA", config=cfg)
        )
        malkuth = load_health_check_config(
            _make_bot(bot_id="malkuth", display_name="MALKUTH", config=cfg)
        )
        self.assertEqual(plana.port, 18080)
        self.assertEqual(arona.port, 18081)
        self.assertEqual(malkuth.port, 18082)

    def test_disabled_flag(self) -> None:
        cfg = load_health_check_config(
            _make_bot(config={"health_check": {"enabled": False}})
        )
        self.assertFalse(cfg.enabled)

    def test_public_host_builds_monitor_urls(self) -> None:
        cfg = {
            "health_check": {
                "public_host": "monitor.example.com",
                "public_scheme": "https",
            }
        }
        plana = load_health_check_config(_make_bot(bot_id="plana", config=cfg))
        arona = load_health_check_config(
            _make_bot(bot_id="arona", display_name="ARONA", config=cfg)
        )
        malkuth = load_health_check_config(
            _make_bot(bot_id="malkuth", display_name="MALKUTH", config=cfg)
        )
        self.assertEqual(plana.public_url, "https://monitor.example.com:8080/health")
        self.assertEqual(arona.public_url, "https://monitor.example.com:8081/health")
        self.assertEqual(malkuth.public_url, "https://monitor.example.com:8082/health")
        self.assertEqual(plana.local_url, "http://127.0.0.1:8080/health")


class HealthCheckNotifyTests(unittest.TestCase):
    def test_startup_notify_logs_url_once(self) -> None:
        bot = _make_bot()
        _mark_healthy(bot)
        with self.assertLogs("MOMOKA.utilities.health_check", level="INFO") as captured:
            notify_health_startup(bot)
            notify_health_startup(bot)
        url_logs = [line for line in captured.output if "health check URL" in line]
        self.assertEqual(len(url_logs), 1)
        self.assertIn("http://127.0.0.1:", url_logs[0])

    def test_describe_health_item_ok_when_ready(self) -> None:
        bot = _make_bot()
        _mark_healthy(bot)
        bot.health_server = SimpleNamespace(
            running=True,
            config=load_health_check_config(bot),
        )
        item = describe_health_item(bot)
        self.assertEqual(item["status"], "ok")
        self.assertEqual(item["http_status"], 200)
        self.assertEqual(item["service"], "PLANA")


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
            public_url=None,
            local_url=f"http://127.0.0.1:{port}/health",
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
            public_url=None,
            local_url=f"http://127.0.0.1:{port}/health",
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
        plana_port = self._free_port()
        arona_port = self._free_port()
        # 念のため衝突していたら取り直す
        while arona_port == plana_port:
            arona_port = self._free_port()
        cfg = {
            "health_check": {
                "enabled": True,
                "host": "127.0.0.1",
                "plana": {"port": plana_port, "host": "127.0.0.1"},
                "arona": {"port": arona_port, "host": "127.0.0.1"},
            }
        }
        plana = _make_bot(bot_id="plana", display_name="PLANA", config=cfg)
        arona = _make_bot(bot_id="arona", display_name="ARONA", config=cfg)
        _mark_healthy(plana)
        _mark_healthy(arona)
        servers = []
        try:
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
            public_url=None,
            local_url=f"http://127.0.0.1:{port}/health",
        )
        server = HealthCheckServer(bot, cfg)
        started = await server.start()
        self.assertFalse(started)
        self.assertFalse(server.running)
        with self.assertRaises(OSError):
            await asyncio.open_connection("127.0.0.1", port)


if __name__ == "__main__":
    unittest.main()
