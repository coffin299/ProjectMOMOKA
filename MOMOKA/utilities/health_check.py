# Discord Bot 稼働状態を外部監視向けに公開する HTTP ヘルスチェック。
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional

from aiohttp import web

logger = logging.getLogger(__name__)

# 既定の待受
_DEFAULT_HOST = "0.0.0.0"
# PLANA 既定ポート（指示書のデフォルト）
_DEFAULT_PORT_PLANA = 8080
# ARONA 既定ポート（同一ホスト競合回避）
_DEFAULT_PORT_ARONA = 8081
# MALKUTH 既定ポート（同一ホスト競合回避）
_DEFAULT_PORT_MALKUTH = 8082
# 真偽値として真とみなす文字列
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
# 真偽値として偽とみなす文字列
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
# イベントループ応答確認の上限秒
_LOOP_PING_TIMEOUT_SECONDS = 2.0
# YAML プレースホルダ（公開 URL 未設定扱い）
_PUBLIC_HOST_PLACEHOLDERS = frozenset({"", "YOUR_PUBLIC_HOST"})


def _as_mapping(raw: Any) -> Dict[str, Any]:
    """dict 以外は空 mapping にする。"""
    # Mapping なら dict 化して返す
    if isinstance(raw, Mapping):
        return dict(raw)
    # それ以外は空
    return {}


def _cfg_text(raw: Any) -> Optional[str]:
    """設定値を非空文字列にする。空なら None。"""
    # 未設定
    if raw is None:
        return None
    # 前後空白を除く
    text = str(raw).strip()
    # 空文字は未設定
    if not text:
        return None
    return text


def _parse_bool(raw: Any, default: bool) -> bool:
    """YAML の真偽値を解釈する。不正値は既定へ倒す。"""
    # 未設定は既定
    if raw is None:
        return default
    # YAML の bool はそのまま
    if isinstance(raw, bool):
        return raw
    # 小文字化して比較する
    lowered = str(raw).strip().lower()
    # 真
    if lowered in _TRUE_VALUES:
        return True
    # 偽
    if lowered in _FALSE_VALUES:
        return False
    # 不正値は警告して既定
    logger.warning("Invalid boolean health_check value %r; using default %s", raw, default)
    return default


def _parse_port(raw: Any, default: int) -> int:
    """YAML のポート番号を解釈する。不正値は既定へ倒す。"""
    # 未設定は既定
    if raw is None or raw == "":
        return default
    try:
        # 整数化する
        port = int(raw)
    except (TypeError, ValueError):
        # 数値でない
        logger.warning("Invalid health check port %r; using default %s", raw, default)
        return default
    # 範囲外は既定
    if port < 1 or port > 65535:
        logger.warning("Health check port %s is out of range; using default %s", port, default)
        return default
    # 正常値
    return port


def default_port_for_bot(bot_id: str) -> int:
    """Bot ID ごとの既定ポートを返す。"""
    # 正規化した bot_id
    normalized = str(bot_id).strip().lower()
    # ARONA は 8081
    if normalized == "arona":
        return _DEFAULT_PORT_ARONA
    # MALKUTH は 8082
    if normalized == "malkuth":
        return _DEFAULT_PORT_MALKUTH
    # それ以外（PLANA 含む）は 8080
    return _DEFAULT_PORT_PLANA


def service_name_from_bot(bot: Any) -> str:
    """公開用サービス名を Bot から取り出す。"""
    # 表示名を優先する
    raw = str(getattr(bot, "display_name", "") or "").strip()
    # ログ用の角括弧を外す
    if raw.startswith("[") and raw.endswith("]") and len(raw) >= 2:
        raw = raw[1:-1].strip()
    # 表示名があれば返す
    if raw:
        return raw
    # 無ければ bot_id を大文字にする
    bot_id = str(getattr(bot, "bot_id", "") or "bot").strip()
    return bot_id.upper() or "BOT"


@dataclass(frozen=True)
class HealthCheckConfig:
    """1 Bot 分のヘルスチェック待受設定。"""

    # HTTP サーバを起動するか
    enabled: bool
    # bind アドレス
    host: str
    # bind ポート
    port: int
    # JSON の service フィールド
    service_name: str
    # ログ用 bot_id
    bot_id: str
    # 外部監視向け公開 URL（未設定なら None）
    public_url: Optional[str]
    # ホスト上で叩けるローカル URL
    local_url: str


def _health_check_root(bot: Any) -> Dict[str, Any]:
    """bot.config から health_check ブロックを取り出す。"""
    # マージ済み設定
    config = getattr(bot, "config", None)
    # dict でなければ空
    root = _as_mapping(config)
    # health_check 節
    return _as_mapping(root.get("health_check"))


def load_health_check_config(bot: Any) -> HealthCheckConfig:
    """YAML（bot.config.health_check）から Bot 単位の設定を組み立てる。"""
    # Bot ID を正規化する
    bot_id = str(getattr(bot, "bot_id", "") or "plana").strip().lower() or "plana"
    # 共通設定
    shared = _health_check_root(bot)
    # Bot 別設定
    per_bot = _as_mapping(shared.get(bot_id))
    # 共通 enabled が false なら全体停止
    shared_enabled = _parse_bool(shared.get("enabled"), True)
    # Bot 別 enabled（未設定は true）
    bot_enabled = _parse_bool(per_bot.get("enabled"), True)
    # 両方 true のときだけ起動する
    enabled = bool(shared_enabled and bot_enabled)
    # Host: Bot 別 → 共通 → 0.0.0.0
    host = _cfg_text(per_bot.get("host")) or _cfg_text(shared.get("host")) or _DEFAULT_HOST
    # ポート既定は Bot ごと
    default_port = default_port_for_bot(bot_id)
    # Bot 別 port のみ使う（共通 port は衝突するので持たない）
    port = _parse_port(per_bot.get("port"), default_port)
    # ローカル確認用 URL（bind が 0.0.0.0 でも loopback で叩ける）
    local_url = f"http://127.0.0.1:{port}/health"
    # 公開 URL を組み立てる
    public_url = _resolve_public_url(shared, per_bot, port)
    # 設定を返す
    return HealthCheckConfig(
        enabled=enabled,
        host=host,
        port=port,
        service_name=service_name_from_bot(bot),
        bot_id=bot_id,
        public_url=public_url,
        local_url=local_url,
    )


def _normalize_public_url(raw: str) -> Optional[str]:
    """公開 URL を http(s) の /health に正規化する。"""
    # 前後空白と末尾スラッシュを除く
    text = str(raw or "").strip().rstrip("/")
    # 空は未設定
    if not text:
        return None
    # http(s) 以外は拒否する
    if not (text.startswith("http://") or text.startswith("https://")):
        logger.warning("Ignoring invalid health check public URL: %s", raw)
        return None
    # 既に /health ならそのまま
    if text.endswith("/health"):
        return text
    # パスが無ければ /health を付ける
    return f"{text}/health"


def _resolve_public_url(
    shared: Mapping[str, Any],
    per_bot: Mapping[str, Any],
    port: int,
) -> Optional[str]:
    """Bot 別 public_url → 共通 public_host の順で公開 URL を決める。"""
    # Bot 別の完全 URL
    explicit = _cfg_text(per_bot.get("public_url"))
    # あれば正規化して返す
    if explicit:
        return _normalize_public_url(explicit)
    # 公開ホスト名
    public_host = _cfg_text(shared.get("public_host"))
    # 未設定・プレースホルダは公開 URL なし
    if not public_host or public_host in _PUBLIC_HOST_PLACEHOLDERS:
        return None
    # スキーム（既定 http）
    scheme = (_cfg_text(shared.get("public_scheme")) or "http").lower()
    # http/https 以外は http に倒す
    if scheme not in ("http", "https"):
        logger.warning("Invalid health check public scheme %r; using http", scheme)
        scheme = "http"
    # ホストにスキームが混ざっていたら剥がす
    host = public_host.replace("https://", "").replace("http://", "").strip().strip("/")
    # 空ホストは無効
    if not host:
        return None
    # 監視 URL を組み立てる
    return f"{scheme}://{host}:{port}/health"


class HealthState:
    """Gateway / 初期化フラグと、ヘルス状態変化ログを持つ。"""

    def __init__(self, *, service_name: str, bot_id: str) -> None:
        # 公開サービス名
        self.service_name = service_name
        # ログ用 ID
        self.bot_id = bot_id
        # setup_hook 完了
        self.initialized = False
        # Gateway が READY / RESUMED 済みか
        self.gateway_connected = False
        # 一度でも READY になったか（再接続判定用）
        self.had_ready = False
        # 前回ログしたヘルス（None は未記録）
        self._last_logged_healthy: Optional[bool] = None

    def mark_initialized(self) -> None:
        """Bot 初期化完了を記録する。"""
        # フラグを立てる
        self.initialized = True

    def mark_gateway_connecting(self) -> None:
        """Gateway 接続開始。再接続完了までは異常のまま。"""
        # 切断後の再接続中は connected を立てない
        if self.had_ready and not self.gateway_connected:
            # 再接続試行をログする
            logger.info("%s Discord Gateway reconnecting", self.service_name)

    def mark_gateway_disconnected(self) -> None:
        """Gateway 切断を記録する。"""
        # 既に切断済みなら重複ログを避ける
        already_down = not self.gateway_connected
        # 切断状態にする
        self.gateway_connected = False
        # 初回 READY 前の切断は起動過程なので詳細を抑える
        if self.had_ready and not already_down:
            logger.warning("%s Discord Gateway disconnected", self.service_name)
        # 状態変化を記録する
        self.note_health(False)

    def mark_gateway_ready(self) -> None:
        """READY 受信で Gateway 正常とする。"""
        # 再接続後の READY か
        resumed_after_drop = self.had_ready and not self.gateway_connected
        # 接続済みにする
        self.gateway_connected = True
        # READY 経験あり
        self.had_ready = True
        # 再接続なら resume 相当として残す
        if resumed_after_drop:
            logger.info("%s Discord Gateway reconnected", self.service_name)
        else:
            # 初回接続
            logger.info("%s Discord Gateway connected", self.service_name)

    def mark_gateway_resumed(self) -> None:
        """RESUME 成功で Gateway 正常に戻す。"""
        # 接続済みにする
        self.gateway_connected = True
        # READY 経験あり（念のため）
        self.had_ready = True
        # 再接続ログ
        logger.info("%s Discord Gateway reconnected", self.service_name)

    def mark_closed(self) -> None:
        """Bot 終了に合わせて切断扱いにする。"""
        # Gateway を落とす
        self.gateway_connected = False
        # 状態変化を記録する
        self.note_health(False)

    def note_health(self, healthy: bool) -> None:
        """ヘルスの変化だけをログする。"""
        # 前回と同じなら何もしない
        if self._last_logged_healthy is healthy:
            return
        # 今回値を覚える
        self._last_logged_healthy = healthy
        # 正常復帰
        if healthy:
            logger.info("%s health check status changed: ok", self.service_name)
            return
        # 異常へ遷移
        logger.warning("%s health check status changed: down", self.service_name)


# aiohttp Application キー（文字列キー警告を避ける）
_APP_BOT = web.AppKey("health_bot", object)
_APP_STATE = web.AppKey("health_state", HealthState)
_APP_SERVICE = web.AppKey("health_service", str)


def attach_health_state(bot: Any) -> HealthState:
    """Bot に HealthState を載せる（既存なら再利用）。"""
    # 既存を返す
    existing = getattr(bot, "health_state", None)
    # HealthState ならそのまま
    if isinstance(existing, HealthState):
        return existing
    # 新規作成
    state = HealthState(
        service_name=service_name_from_bot(bot),
        bot_id=str(getattr(bot, "bot_id", "") or ""),
    )
    # Bot へ載せる
    bot.health_state = state
    return state


def _gateway_socket_ok(bot: Any) -> bool:
    """discord.py の WebSocket が生きているかを見る。"""
    # ws 属性が無いテスト用 Bot はフラグ側に任せる
    if not hasattr(bot, "ws"):
        return True
    # 切断中は ws が None
    ws = getattr(bot, "ws", None)
    # None なら異常
    if ws is None:
        return False
    # socket が閉じていれば異常（属性が無ければ開いているとみなす）
    socket = getattr(ws, "socket", None)
    # socket があり closed なら異常
    if socket is not None and bool(getattr(socket, "closed", False)):
        return False
    # 問題なし
    return True


def evaluate_health_sync(bot: Any, state: HealthState) -> bool:
    """同期的に判定できる条件だけを見る。"""
    # 初期化未完了は異常
    if not state.initialized:
        return False
    # READY 前は異常
    if not bool(bot.is_ready()):
        return False
    # close 済みは異常
    if bool(bot.is_closed()):
        return False
    # 再接続中フラグ
    if not state.gateway_connected:
        return False
    # ソケット実体
    if not _gateway_socket_ok(bot):
        return False
    # ここまで通れば同期条件は満たす
    return True


async def event_loop_responsive(timeout: float = _LOOP_PING_TIMEOUT_SECONDS) -> bool:
    """同一イベントループがコールバックを処理できるか確認する。"""
    # 実行中ループを取る
    loop = asyncio.get_running_loop()
    # 止まっていれば異常
    if loop.is_closed() or not loop.is_running():
        return False
    # 完了通知用 Future
    fut: asyncio.Future[bool] = loop.create_future()

    def _mark_alive() -> None:
        # まだ未完了なら生存を通知する
        if not fut.done():
            fut.set_result(True)

    # 次のループ周期で実行する
    loop.call_soon(_mark_alive)
    try:
        # 期限内に動けば応答可能
        await asyncio.wait_for(fut, timeout=timeout)
        return True
    except asyncio.TimeoutError:
        # ループが詰まっている
        return False


async def evaluate_health(bot: Any, state: HealthState) -> bool:
    """指示書の全条件で正常判定する。"""
    # 同期条件が落ちていれば即異常
    if not evaluate_health_sync(bot, state):
        return False
    # ループ応答
    if not await event_loop_responsive():
        return False
    # 正常
    return True


async def health_handler(request: web.Request) -> web.Response:
    """GET/HEAD /health。内部情報は返さない。"""
    # Bot と状態をアプリから取る
    bot = request.app[_APP_BOT]
    state: HealthState = request.app[_APP_STATE]
    service_name = str(request.app[_APP_SERVICE])
    try:
        # 稼働判定
        healthy = await evaluate_health(bot, state)
    except Exception:
        # 判定失敗は異常扱い。詳細はログのみ
        logger.exception("%s health check evaluation failed", service_name)
        healthy = False
    # 変化があればログする（毎回のリクエストは出さない）
    state.note_health(healthy)
    # ステータスと本文を組み立てる
    status_code = 200 if healthy else 503
    payload = {
        "status": "ok" if healthy else "down",
        "service": service_name,
    }
    # JSON で返す
    return web.json_response(payload, status=status_code)


def create_health_app(bot: Any, state: HealthState, service_name: str) -> web.Application:
    """/health のみを持つ aiohttp アプリを作る。"""
    # アプリ生成
    app = web.Application()
    # ハンドラ参照
    app[_APP_BOT] = bot
    app[_APP_STATE] = state
    app[_APP_SERVICE] = service_name
    # GET と HEAD（add_get は既定で HEAD も受ける）
    app.router.add_get("/health", health_handler, allow_head=True)
    return app


class HealthCheckServer:
    """1 Bot 分のヘルスチェック HTTP サーバ。"""

    def __init__(self, bot: Any, config: Optional[HealthCheckConfig] = None) -> None:
        # 対象 Bot
        self.bot = bot
        # 設定（未指定なら環境変数から）
        self.config = config or load_health_check_config(bot)
        # Gateway 状態
        self.state = attach_health_state(bot)
        # aiohttp 資源
        self._runner: Optional[web.AppRunner] = None
        self._site: Optional[web.TCPSite] = None

    @property
    def running(self) -> bool:
        """待受中なら True。"""
        return self._runner is not None

    async def start(self) -> bool:
        """HTTP サーバを起動する。失敗しても Bot 本体は止めない。"""
        # 無効なら起動しない
        if not self.config.enabled:
            logger.info(
                "%s health check server disabled",
                self.config.service_name,
            )
            return False
        # 二重起動防止
        if self._runner is not None:
            return True
        # アプリを組む
        app = create_health_app(self.bot, self.state, self.config.service_name)
        # アクセスログは出さない
        runner = web.AppRunner(app, access_log=None)
        try:
            # セットアップ
            await runner.setup()
            # 指定ホスト / ポートで待受
            site = web.TCPSite(runner, self.config.host, self.config.port)
            await site.start()
        except OSError as exc:
            # bind 失敗など
            logger.error(
                "%s health check server failed to start on %s:%s: %s",
                self.config.service_name,
                self.config.host,
                self.config.port,
                exc,
            )
            # 途中資源を捨てる
            await runner.cleanup()
            return False
        except Exception as exc:
            # その他の起動失敗
            logger.error(
                "%s health check server failed to start: %s",
                self.config.service_name,
                exc,
                exc_info=True,
            )
            await runner.cleanup()
            return False
        # 成功したら保持する
        self._runner = runner
        self._site = site
        # 起動ログ（内部ホスト情報は運用ログとして残す。HTTP 応答には出さない）
        logger.info(
            "%s health check server started: port=%s",
            self.config.service_name,
            self.config.port,
        )
        # 起動直後は READY 前なので down を記録する
        self.state.note_health(False)
        return True

    async def stop(self) -> None:
        """HTTP サーバを停止して資源を解放する。"""
        # 未起動なら何もしない
        if self._runner is None:
            return
        # 停止ログ
        logger.info(
            "%s health check server stopping",
            self.config.service_name,
        )
        try:
            # ランナー掃除
            await self._runner.cleanup()
        except Exception as exc:
            # 停止失敗でも参照は切る
            logger.warning(
                "%s health check server cleanup failed: %s",
                self.config.service_name,
                exc,
            )
        # 参照を外す
        self._runner = None
        self._site = None
        # 停止完了
        logger.info(
            "%s health check server stopped",
            self.config.service_name,
        )


async def start_health_servers(bots: Iterable[Any]) -> List[HealthCheckServer]:
    """複数 Bot のヘルスチェックを独立起動する。"""
    # 起動したサーバ一覧
    servers: List[HealthCheckServer] = []
    # Bot ごとに独立して起動する
    for bot in bots:
        # 状態を先に載せる
        attach_health_state(bot)
        # サーバ生成
        server = HealthCheckServer(bot)
        # 失敗しても次の Bot は続ける
        await server.start()
        # 停止用に保持する
        servers.append(server)
        # Bot からも止められるようにする
        bot.health_server = server
    return servers


def describe_health_item(bot: Any) -> dict:
    """GUI / 起動通知向けの 1 Bot 分ステータス。"""
    # サーバがあればその設定を使う
    server = getattr(bot, "health_server", None)
    # 設定を解決する
    if server is not None and getattr(server, "config", None) is not None:
        config = server.config
        running = bool(getattr(server, "running", False))
    else:
        # 未起動でも環境変数から表示用設定を作る
        config = load_health_check_config(bot)
        running = False
    # Gateway 状態
    state = attach_health_state(bot)
    # 無効
    if not config.enabled:
        status = "disabled"
        http_status = None
        healthy = False
    # HTTP が上がっていない
    elif not running:
        status = "down"
        http_status = None
        healthy = False
    else:
        # 同期判定（GUI スナップショットは Bot ループ上）
        healthy = evaluate_health_sync(bot, state)
        status = "ok" if healthy else "down"
        http_status = 200 if healthy else 503
    # 内部情報を含めない表示用辞書
    return {
        "bot_id": config.bot_id,
        "service": config.service_name,
        "status": status,
        "healthy": healthy,
        "http_status": http_status,
        "enabled": config.enabled,
        "running": running,
        "port": config.port,
        "local_url": config.local_url,
        "public_url": config.public_url,
    }


def collect_health_snapshot() -> dict:
    """登録済み全 Bot のヘルス一覧。"""
    # 循環 import 回避
    from MOMOKA.bots.registry import registry

    # 結果行
    items = []
    # 登録順で集める
    for _bot_id, bot, _display in registry.iter_entries():
        items.append(describe_health_item(bot))
    return {"items": items}


def notify_health_startup(bot: Any) -> None:
    """初回 READY 時に監視 URL をログへ出す（Discord ログチャンネルにも流れる）。"""
    # 再接続 READY では再送しない
    if bool(getattr(bot, "_health_startup_notified", False)):
        return
    # 送信済みにする
    bot._health_startup_notified = True
    # 表示用ステータス
    item = describe_health_item(bot)
    # 無効ならその旨だけ
    if not item["enabled"]:
        logger.info("%s health check disabled", item["service"])
        return
    # 公開 URL が無ければローカル URL を案内する
    public = item["public_url"] or "(set health_check.public_host in configs/health_check_config.yaml)"
    # 起動通知（運用者がコピーしやすい1行）
    logger.info(
        "%s health check URL: public=%s local=%s status=%s",
        item["service"],
        public,
        item["local_url"],
        item["status"],
    )


async def stop_health_servers(servers: Iterable[HealthCheckServer]) -> None:
    """全ヘルスチェックサーバを止める。"""
    # 1 台ずつ止める
    for server in servers:
        # 例外は個別に握る
        try:
            await server.stop()
        except Exception as exc:
            logger.warning(
                "%s health check server stop failed: %s",
                server.config.service_name,
                exc,
            )
