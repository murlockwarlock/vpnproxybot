"""End-to-end tests with real TCP aiohttp servers and file-backed WAL SQLite DBs.

Covers:
- Alert routing (`TECH_ALERT_IDS` vs `notification_recipient_ids`), secret/PII
  redaction, deterministic deduplication, and cooldown revert on Telegram failure.
- `MARZBAN_HEALTH_CHECK_ENABLED=false` guard and tech-only infra alerts.
- Durable `AdaptWebEventOutbox` end-to-end across real `bot` and `webstore`
  HTTP servers (happy path, webstore downtime + restart recovery, concurrent
  HMAC replay deduplication, `409` unpaid retry, `403` permanent failure,
  expired lease reclamation, and retry exhaustion alerting `ops`).
- `adapt-sub` stale-on-error cache across real upstream and proxy HTTP servers
  (always-upstream-first, `5xx` and TCP-down stale fallback, strict `x-hwid` /
  `User-Agent` / query isolation, `expire` and `total` quota enforcement,
  `404` revocation eviction, `BYPASS` on missing `subscription-userinfo`,
  HTML exclusion, LRU eviction, gzip compression, and fresh recovery).
- Deploy runner `Host.wait_health` 60s default timeout.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import hashlib
import hmac
import json
import socket
import sqlite3
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
import aiohttp
from aiohttp import web
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

REPO_ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _hmac_sig(secret: str, raw_body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


class _FakeTelegramServer:
    """Real local HTTP server speaking the Telegram Bot API `sendMessage` route."""

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.status_code: int = 200
        self.runner: web.AppRunner | None = None
        self.base_url: str = ""

    async def start(self) -> str:
        async def handle_send_message(request: web.Request) -> web.Response:
            content_type = request.headers.get("Content-Type", "")
            if "application/json" in content_type:
                data = dict(await request.json())
            else:
                post = await request.post()
                data = {k: str(v) for k, v in post.items()}
            data["_token"] = request.match_info["token"]
            self.messages.append(data)
            if self.status_code != 200:
                return web.json_response(
                    {"ok": False, "error_code": self.status_code, "description": "boom"},
                    status=self.status_code,
                )
            return web.json_response(
                {
                    "ok": True,
                    "result": {
                        "message_id": len(self.messages),
                        "date": 1797400000,
                        "chat": {"id": int(data["chat_id"]), "type": "private"},
                        "text": str(data.get("text", "")),
                    },
                }
            )

        app = web.Application()
        app.router.add_post("/bot{token}/sendMessage", handle_send_message)
        app.router.add_post("/bot{token}/sendDocument", handle_send_message)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        port = _free_port()
        site = web.TCPSite(self.runner, "127.0.0.1", port)
        await site.start()
        self.base_url = f"http://127.0.0.1:{port}"
        return self.base_url

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    def make_aiogram_bot(self, token: str = "123456:TESTTOKEN_ABCDEFGHIJKLMNOPQRSTUV") -> Bot:
        session = AiohttpSession(api=TelegramAPIServer.from_base(self.base_url))
        return Bot(token=token, session=session)


async def _make_wal_session_factory(db_path: Path, base) -> tuple[Any, async_sessionmaker]:
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)

    @event.listens_for(engine.sync_engine, "connect")
    def _pragmas(dbapi_conn, _record):
        raw = getattr(dbapi_conn, "driver_connection", dbapi_conn)
        native = getattr(raw, "_conn", raw)
        if isinstance(native, sqlite3.Connection):
            cur = native.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=10000")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    async with engine.begin() as conn:
        await conn.run_sync(base.metadata.create_all)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# ── 1. Alert routing, redaction & deduplication ───────────────────────────────


@pytest.mark.asyncio
async def test_webstore_error_middleware_real_http_routing_redaction_and_dedupe(monkeypatch):
    from bot.config import settings as bot_settings
    from bot.services.alert_routing import AlertDeduplicator
    from webstore import __main__ as ws_main
    from webstore import alerts as ws_alerts
    from webstore.config import settings as ws_settings

    tg = _FakeTelegramServer()
    base_url = await tg.start()
    now = [1000.0]
    deduper = AlertDeduplicator(default_cooldown_seconds=600.0, clock=lambda: now[0])

    monkeypatch.setenv("TELEGRAM_API_BASE_URL", base_url)
    monkeypatch.setattr(ws_alerts, "default_alert_deduplicator", deduper)
    monkeypatch.setattr(ws_settings, "admin_bot_token", "999888:REAL_TEST_TOKEN_ABCDEFGHIJKLMNOP")
    monkeypatch.setattr(ws_settings, "telegram_proxy", "")
    monkeypatch.setattr(ws_settings, "admin_ids", [1001, 1002])
    monkeypatch.setattr(ws_settings, "owner_ids", [1001])
    monkeypatch.setattr(ws_settings, "support_agent_ids", [1003])
    monkeypatch.setattr(ws_settings, "support_only_notification_ids", [])
    monkeypatch.setattr(ws_settings, "tech_alert_ids", [1001])
    monkeypatch.setattr(bot_settings, "admin_ids", [])
    monkeypatch.setattr(bot_settings, "owner_ids", [])
    monkeypatch.setattr(bot_settings, "support_agent_ids", [])
    monkeypatch.setattr(bot_settings, "support_only_notification_ids", [])
    monkeypatch.setattr(bot_settings, "tech_alert_ids", [])

    secret_uuid = "be86d89b-cf16-4a01-8491-b227a3ebd967"

    async def boom_handler(_request: web.Request) -> web.Response:
        orig = sqlite3.OperationalError(
            "database is locked via http://proxyuser:SuperSecretPass99@127.0.0.1:3128 "
            "and bot123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ12345 "
            "and https://sub.vhq-connect.online/f3c9ef6bff884de8"
        )
        raise OperationalError(
            "UPDATE web_orders SET status=?, marzban_username=?, subscription_url=?, contact=? WHERE id=?",
            (
                "delivered",
                f"adapt_{secret_uuid}",
                f"https://darimiru.xyz/vpnbot/adapt-sub/{secret_uuid}",
                "alice@example.com",
                291,
            ),
            orig,
        )

    app = web.Application(middlewares=[ws_main.error_alert_middleware])
    app.router.add_post("/api/store/orders/{order_id}/boom", boom_handler)
    runner = web.AppRunner(app)
    await runner.setup()
    port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", port).start()

    try:
        async with aiohttp.ClientSession() as http:
            for idx in range(5):
                async with http.post(
                    f"http://127.0.0.1:{port}/api/store/orders/ord{idx}/boom"
                    "?profile_token=tok_secret_123&email=bob@example.com"
                ) as resp:
                    assert resp.status == 500

            assert len(tg.messages) == 1
            first = tg.messages[0]
            assert int(first["chat_id"]) == 1001
            text = str(first["text"])
            assert "[parameters: &lt;redacted&gt;]" in text
            assert "http://&lt;redacted&gt;@127.0.0.1:3128" in text
            assert "bot&lt;redacted&gt;" in text
            for forbidden in (
                "SuperSecretPass99",
                "proxyuser",
                secret_uuid,
                "alice@example.com",
                "bob@example.com",
                "tok_secret_123",
                "ABCDEFGHIJKLMNOPQRSTUVWXYZ12345",
                "f3c9ef6bff884de8",
            ):
                assert forbidden not in text

            # Advance past cooldown -> next error emits suppressed count.
            now[0] += 601.0
            async with http.post(f"http://127.0.0.1:{port}/api/store/orders/ord99/boom") as resp:
                assert resp.status == 500
            assert len(tg.messages) == 2
            assert "(+4 аналогичных пропущено)" in str(tg.messages[1]["text"])

            # Empty TECH_ALERT_IDS falls back to ops notification_recipient_ids (excluding support-only 1003).
            monkeypatch.setattr(ws_settings, "tech_alert_ids", [])
            deduper.clear()
            tg.messages.clear()
            async with http.post(f"http://127.0.0.1:{port}/api/store/orders/ord100/boom") as resp:
                assert resp.status == 500
            assert sorted(int(m["chat_id"]) for m in tg.messages) == [1001, 1002]
    finally:
        await runner.cleanup()
        await tg.stop()


@pytest.mark.asyncio
async def test_webstore_alert_failed_telegram_delivery_reverts_cooldown(monkeypatch):
    from bot.services.alert_routing import AlertDeduplicator
    from webstore import alerts as ws_alerts
    from webstore import telegram_notify
    from webstore.config import settings as ws_settings

    tg = _FakeTelegramServer()
    tg.status_code = 500
    base_url = await tg.start()
    deduper = AlertDeduplicator(default_cooldown_seconds=600.0, clock=lambda: 50.0)

    monkeypatch.setenv("TELEGRAM_API_BASE_URL", base_url)
    monkeypatch.setattr(telegram_notify.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(ws_settings, "admin_bot_token", "999888:TOKEN_ABCDEFGHIJKLMNOPQRSTUVWX")
    monkeypatch.setattr(ws_settings, "telegram_proxy", "")
    monkeypatch.setattr(ws_settings, "tech_alert_ids", [2001])

    try:
        ok1 = await ws_alerts.notify_webstore_error(
            "Startup error",
            dedupe_key="startup:db",
            deduplicator=deduper,
        )
        assert ok1 is False
        assert len(tg.messages) == 3  # 3 HTTP retries against local 500 server

        # Telegram recovers at the exact same timestamp -> must NOT be suppressed.
        tg.status_code = 200
        ok2 = await ws_alerts.notify_webstore_error(
            "Startup error",
            dedupe_key="startup:db",
            deduplicator=deduper,
        )
        assert ok2 is True
        assert len(tg.messages) == 4
        assert "пропущено" not in str(tg.messages[-1]["text"])
    finally:
        await tg.stop()


@pytest.mark.asyncio
async def test_bot_notify_admins_issue_real_aiogram_channels_and_redaction(monkeypatch):
    from bot.config import settings as bot_settings
    from bot.services.alert_routing import AlertDeduplicator
    from bot.services import notifications

    tg = _FakeTelegramServer()
    await tg.start()
    bot = tg.make_aiogram_bot()
    now = [100.0]
    deduper = AlertDeduplicator(default_cooldown_seconds=300.0, clock=lambda: now[0])

    monkeypatch.setattr(bot_settings, "admin_ids", [10, 20])
    monkeypatch.setattr(bot_settings, "owner_ids", [10])
    monkeypatch.setattr(bot_settings, "support_agent_ids", [30])
    monkeypatch.setattr(bot_settings, "support_only_notification_ids", [])
    monkeypatch.setattr(bot_settings, "tech_alert_ids", [10])

    try:
        sent_tech = await notifications.notify_admins_issue(
            bot,
            title="Tech failure",
            details=[
                "User: client@example.com",
                "Proxy: socks5://u:secretpw@127.0.0.1:1080",
                "URL: https://darimiru.xyz/vpnbot/adapt-sub/11111111-1111-1111-1111-111111111111",
            ],
            channel="tech",
            dedupe_key="err:proxy",
            deduplicator=deduper,
        )
        assert sent_tech is True
        # Duplicate inside cooldown is suppressed.
        sent_dup = await notifications.notify_admins_issue(
            bot,
            title="Tech failure",
            details=["again"],
            channel="tech",
            dedupe_key="err:proxy",
            deduplicator=deduper,
        )
        assert sent_dup is False
        assert [int(m["chat_id"]) for m in tg.messages] == [10]
        tech_text = str(tg.messages[0]["text"])
        assert "client@example.com" not in tech_text
        assert "secretpw" not in tech_text
        assert "11111111-1111-1111-1111-111111111111" not in tech_text

        tg.messages.clear()
        sent_ops = await notifications.notify_admins_issue(
            bot,
            title="Заказ требует проверки",
            details=[
                "Контакт: buyer@example.com",
                "Ошибка: http://u:secretpw@127.0.0.1:3128",
            ],
            channel="ops",
            deduplicator=deduper,
        )
        assert sent_ops is True
        assert sorted(int(m["chat_id"]) for m in tg.messages) == [10, 20]
        ops_text = str(tg.messages[0]["text"])
        assert "buyer@example.com" in ops_text
        assert "secretpw" not in ops_text
    finally:
        await bot.session.close()
        await tg.stop()


@pytest.mark.asyncio
async def test_health_check_skips_marzban_when_disabled_and_alerts_tech_only(tmp_path, monkeypatch):
    from bot.config import settings as bot_settings
    from bot.models import Base as BotBase, Server
    from bot.services import health_check

    engine, factory = await _make_wal_session_factory(tmp_path / "bot.db", BotBase)
    async with factory() as session:
        session.add(
            Server(
                name="Dead-Marzban",
                host="127.0.0.1",
                location="Tallinn",
                api_url="http://127.0.0.1:1",
                is_active=False,
            )
        )
        await session.commit()

    def _forbidden_marzban(*_args, **_kwargs):
        raise AssertionError("MarzbanAPI must not be called when MARZBAN_HEALTH_CHECK_ENABLED=false")

    monkeypatch.setattr(health_check, "async_session", factory)
    monkeypatch.setattr(health_check, "MarzbanAPI", _forbidden_marzban)
    monkeypatch.setattr(health_check, "_check_relay_health", AsyncMock())
    monkeypatch.setattr(health_check, "_check_cross_upstreams", AsyncMock())
    monkeypatch.setattr(health_check, "_check_webhook_domain_health", AsyncMock())
    monkeypatch.setattr(bot_settings, "marzban_health_check_enabled", False)
    monkeypatch.setattr(bot_settings, "admin_ids", [10, 20])
    monkeypatch.setattr(bot_settings, "owner_ids", [10])
    monkeypatch.setattr(bot_settings, "support_agent_ids", [20])
    monkeypatch.setattr(bot_settings, "tech_alert_ids", [10])

    tg = _FakeTelegramServer()
    await tg.start()
    bot = tg.make_aiogram_bot()
    try:
        await health_check.check_server_health(bot=bot)
        assert tg.messages == []

        await health_check._alert_admins(bot, "Relay down http://user:pass@127.0.0.1:3128", repeat=1)
        assert [int(m["chat_id"]) for m in tg.messages] == [10]
        assert "pass" not in str(tg.messages[0]["text"])
    finally:
        await bot.session.close()
        await tg.stop()
        await engine.dispose()


def test_alert_deduplicator_evicts_oldest_at_max_entries():
    from bot.services.alert_routing import AlertDeduplicator

    gate = AlertDeduplicator(default_cooldown_seconds=600.0, max_entries=3, clock=lambda: 10.0)
    assert gate.acquire("c", "k1")[0] is True
    assert gate.acquire("c", "k2")[0] is True
    assert gate.acquire("c", "k3")[0] is True
    assert gate.acquire("c", "k4")[0] is True
    assert len(gate) == 3
    # k1 was evicted so it is allowed again; k2/k3/k4 stay suppressed.
    assert gate.acquire("c", "k2")[0] is False
    assert gate.acquire("c", "k1")[0] is True


# ── 2. Durable Adapt web-event outbox (real bot + webstore HTTP + WAL DBs) ───


async def _start_webstore_bridge_server(
    port: int,
    *,
    counter: list[int] | None = None,
    delay_seconds: float = 0.0,
) -> web.AppRunner:
    from webstore.routes import handle_internal_adapt_event

    @web.middleware
    async def count_mw(request: web.Request, handler):
        if counter is not None and request.path == "/api/store/internal/adapt-event":
            counter.append(1)
        if delay_seconds > 0:
            await asyncio.sleep(delay_seconds)
        return await handler(request)

    app = web.Application(middlewares=[count_mw])
    app.router.add_post("/api/store/internal/adapt-event", handle_internal_adapt_event)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


async def _start_bot_webhook_server(port: int, bot=None) -> web.AppRunner:
    from bot.webhooks import handle_adapt_webhook

    app = web.Application()
    if bot is not None:
        app["bot"] = bot
    app.router.add_post("/vpnbot/adapt/webhook", handle_adapt_webhook)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", port).start()
    return runner


def _configure_bridge_env(monkeypatch, *, ws_factory, bot_factory, ws_port: int):
    from bot import database as bot_db
    from bot import webhooks as bot_webhooks
    from bot.config import settings as bot_settings
    from bot.services import adapt_web_event_outbox as outbox_mod
    from webstore import database as ws_db
    from webstore import routes as ws_routes
    from webstore.config import settings as ws_settings

    monkeypatch.setattr(bot_db, "async_session", bot_factory)
    monkeypatch.setattr(bot_webhooks, "async_session", bot_factory)
    monkeypatch.setattr(outbox_mod, "async_session", bot_factory)
    monkeypatch.setattr(ws_db, "async_session", ws_factory)
    monkeypatch.setattr(ws_routes, "async_session", ws_factory)

    monkeypatch.setattr(bot_settings, "adapt_webhook_secret", "adapt-hmac-secret")
    monkeypatch.setattr(bot_settings, "webstore_bridge_secret", "bridge-shared-secret")
    monkeypatch.setattr(bot_settings, "webstore_api_base_url", f"http://127.0.0.1:{ws_port}")
    monkeypatch.setattr(bot_settings, "adapt_subscription_base_url", "https://darimiru.xyz")
    monkeypatch.setattr(ws_settings, "bridge_shared_secret", "bridge-shared-secret")
    monkeypatch.setattr(ws_settings, "bot_db_path", "")
    monkeypatch.setattr(ws_settings, "admin_bot_token", "")
    monkeypatch.setattr(ws_settings, "referral_bridge_url", "")
    monkeypatch.setattr(ws_settings, "cashback_enabled", False)

    # Isolate side-effect callbacks to Telegram/bot-bridge; this test verifies
    # real HTTP bot->webstore delivery and real WAL SQLite state transitions.
    monkeypatch.setattr(ws_routes, "_sync_bot_db_subscription_on_fulfillment", lambda _order: None)
    monkeypatch.setattr(ws_routes, "_notify_bot_order_delivered", AsyncMock(return_value={"delivered": False}))
    monkeypatch.setattr(ws_routes, "_notify_admins_webstore", AsyncMock())
    monkeypatch.setattr(ws_routes, "_notify_linked_webstore_user", AsyncMock())
    monkeypatch.setattr(ws_routes, "_sync_referral_credit_for_order", AsyncMock())


def _new_web_order(order_id: str, *, paid_at: datetime | None):
    from webstore.models import WebOrder

    return WebOrder(
        order_id=order_id,
        profile_token=f"prof_{order_id}",
        tariff_key="base_30",
        tariff_label="Базовый • 30 дн",
        days=30,
        amount_rub=125.0,
        original_amount_rub=125.0,
        contact="buyer@example.com",
        status="paid" if paid_at else "pending",
        paid_at=paid_at,
    )


@pytest.mark.asyncio
async def test_adapt_web_event_outbox_e2e_happy_and_downtime_recovery(tmp_path, monkeypatch):
    from bot.models import AdaptWebEventOutbox, Base as BotBase
    from bot.services.adapt_web_event_outbox import process_adapt_web_event_outbox
    from webstore.models import Base as WsBase, WebOrder

    bot_engine, bot_factory = await _make_wal_session_factory(tmp_path / "bot.db", BotBase)
    ws_engine, ws_factory = await _make_wal_session_factory(tmp_path / "webstore.db", WsBase)
    ws_port = _free_port()
    bot_port = _free_port()
    _configure_bridge_env(monkeypatch, ws_factory=ws_factory, bot_factory=bot_factory, ws_port=ws_port)

    base_now = datetime(2026, 12, 16, 10, 0, 0)
    async with ws_factory() as session:
        session.add(_new_web_order("ordhappy", paid_at=base_now))
        session.add(_new_web_order("orddown", paid_at=base_now))
        await session.commit()

    ws_runner = await _start_webstore_bridge_server(ws_port)
    bot_runner = await _start_bot_webhook_server(bot_port)

    try:
        async with aiohttp.ClientSession() as http:
            # Happy path: webstore is UP.
            happy_uuid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1"
            raw_happy = json.dumps(
                {
                    "event": "subs.created",
                    "data": {
                        "subscription_uuid": happy_uuid,
                        "external_user_id": "web_ordhappy",
                    },
                }
            ).encode("utf-8")
            async with http.post(
                f"http://127.0.0.1:{bot_port}/vpnbot/adapt/webhook",
                data=raw_happy,
                headers={"X-Webhook-Signature": _hmac_sig("adapt-hmac-secret", raw_happy)},
            ) as resp:
                assert resp.status == 200

            async with bot_factory() as s:
                row = await s.scalar(
                    select(AdaptWebEventOutbox).where(AdaptWebEventOutbox.external_user_id == "web_ordhappy")
                )
                assert row is not None
                assert row.status == "sent"
                assert row.attempts == 1
                assert row.sent_at is not None
                assert row.lease_token is None

            async with ws_factory() as s:
                order = await s.scalar(select(WebOrder).where(WebOrder.order_id == "ordhappy"))
                assert order is not None
                assert order.status == "delivered"
                assert order.marzban_username == f"adapt_{happy_uuid}"

            # Stop webstore completely -> webhook must still succeed and persist durably.
            await ws_runner.cleanup()
            ws_runner = None

            down_uuid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbb2"
            raw_down = json.dumps(
                {
                    "event": "subs.created",
                    "data": {
                        "subscription_uuid": down_uuid,
                        "external_user_id": "web_orddown",
                    },
                }
            ).encode("utf-8")
            async with http.post(
                f"http://127.0.0.1:{bot_port}/vpnbot/adapt/webhook",
                data=raw_down,
                headers={"X-Webhook-Signature": _hmac_sig("adapt-hmac-secret", raw_down)},
            ) as resp:
                assert resp.status == 200

            async with bot_factory() as s:
                row = await s.scalar(
                    select(AdaptWebEventOutbox).where(AdaptWebEventOutbox.external_user_id == "web_orddown")
                )
                assert row is not None
                assert row.status == "pending"
                assert row.attempts == 1
                assert row.last_error
                due_at = row.next_attempt_at

            # Too early -> drain must not claim yet.
            early = await process_adapt_web_event_outbox(now=due_at - timedelta(seconds=1))
            assert early["claimed"] == 0

            # Restart webstore on the same port -> drain delivers automatically.
            ws_runner = await _start_webstore_bridge_server(ws_port)
            stats = await process_adapt_web_event_outbox(now=due_at + timedelta(seconds=1))
            assert stats == {"claimed": 1, "sent": 1, "retried": 0, "failed": 0}

            async with ws_factory() as s:
                order = await s.scalar(select(WebOrder).where(WebOrder.order_id == "orddown"))
                assert order is not None
                assert order.status == "delivered"
                assert order.marzban_username == f"adapt_{down_uuid}"
    finally:
        await bot_runner.cleanup()
        if ws_runner is not None:
            await ws_runner.cleanup()
        await bot_engine.dispose()
        await ws_engine.dispose()


@pytest.mark.asyncio
async def test_adapt_web_event_outbox_concurrent_replay_deduplicated(tmp_path, monkeypatch):
    from bot.models import AdaptWebEventOutbox, Base as BotBase
    from webstore.models import Base as WsBase, WebOrder

    bot_engine, bot_factory = await _make_wal_session_factory(tmp_path / "bot.db", BotBase)
    ws_engine, ws_factory = await _make_wal_session_factory(tmp_path / "webstore.db", WsBase)
    ws_port = _free_port()
    bot_port = _free_port()
    _configure_bridge_env(monkeypatch, ws_factory=ws_factory, bot_factory=bot_factory, ws_port=ws_port)

    async with ws_factory() as s:
        s.add(_new_web_order("ordrace", paid_at=datetime.utcnow()))
        await s.commit()

    hits: list[int] = []
    ws_runner = await _start_webstore_bridge_server(ws_port, counter=hits, delay_seconds=0.1)
    bot_runner = await _start_bot_webhook_server(bot_port)

    raw = json.dumps(
        {
            "event": "subs.created",
            "data": {
                "subscription_uuid": "cccccccc-cccc-cccc-cccc-ccccccccccc3",
                "external_user_id": "web_ordrace",
            },
        }
    ).encode("utf-8")
    sig = _hmac_sig("adapt-hmac-secret", raw)

    try:
        async with aiohttp.ClientSession() as http:
            async def send_once() -> int:
                async with http.post(
                    f"http://127.0.0.1:{bot_port}/vpnbot/adapt/webhook",
                    data=raw,
                    headers={"X-Webhook-Signature": sig},
                ) as resp:
                    return resp.status

            statuses = await asyncio.gather(send_once(), send_once(), send_once())
            assert statuses == [200, 200, 200]

        async with bot_factory() as s:
            rows = list((await s.scalars(select(AdaptWebEventOutbox))).all())
            assert len(rows) == 1
            assert rows[0].status == "sent"
            assert rows[0].attempts == 1
        assert len(hits) == 1

        async with ws_factory() as s:
            order = await s.scalar(select(WebOrder).where(WebOrder.order_id == "ordrace"))
            assert order is not None and order.status == "delivered"
    finally:
        await bot_runner.cleanup()
        await ws_runner.cleanup()
        await bot_engine.dispose()
        await ws_engine.dispose()


@pytest.mark.asyncio
async def test_adapt_web_event_outbox_409_403_expired_lease_and_exhaustion(tmp_path, monkeypatch):
    from bot.config import settings as bot_settings
    from bot.models import AdaptWebEventOutbox, Base as BotBase
    from bot.services.adapt_web_event_outbox import (
        MAX_ATTEMPTS,
        enqueue_adapt_web_event,
        process_adapt_web_event_outbox,
    )
    from bot.services.alert_routing import default_alert_deduplicator
    from webstore.models import Base as WsBase, WebOrder

    default_alert_deduplicator.clear()
    bot_engine, bot_factory = await _make_wal_session_factory(tmp_path / "bot.db", BotBase)
    ws_engine, ws_factory = await _make_wal_session_factory(tmp_path / "webstore.db", WsBase)
    ws_port = _free_port()
    _configure_bridge_env(monkeypatch, ws_factory=ws_factory, bot_factory=bot_factory, ws_port=ws_port)

    monkeypatch.setattr(bot_settings, "admin_ids", [501, 502])
    monkeypatch.setattr(bot_settings, "owner_ids", [501])
    monkeypatch.setattr(bot_settings, "support_agent_ids", [502])
    monkeypatch.setattr(bot_settings, "tech_alert_ids", [501])

    t0 = datetime(2026, 12, 16, 12, 0, 0)
    async with ws_factory() as s:
        s.add(_new_web_order("ordunpaid", paid_at=None))
        s.add(_new_web_order("ordlease", paid_at=t0))
        await s.commit()

    ws_runner = await _start_webstore_bridge_server(ws_port)
    tg = _FakeTelegramServer()
    await tg.start()
    bot = tg.make_aiogram_bot()

    try:
        # 1) 409 unpaid -> retried -> succeeds once paid_at is committed.
        async with bot_factory() as s:
            r409 = await enqueue_adapt_web_event(
                s,
                event_type="subs.created",
                subscription_uuid="dddddddd-dddd-dddd-dddd-ddddddddddd4",
                external_user_id="web_ordunpaid",
                event_data={"subscription_uuid": "dddddddd-dddd-dddd-dddd-ddddddddddd4", "external_user_id": "web_ordunpaid"},
                now=t0,
            )
            await s.commit()
            r409_id = r409.id

        res1 = await process_adapt_web_event_outbox(bot=bot, event_id=r409_id, now=t0)
        assert res1 == {"claimed": 1, "sent": 0, "retried": 1, "failed": 0}
        async with ws_factory() as s:
            order = await s.scalar(select(WebOrder).where(WebOrder.order_id == "ordunpaid"))
            order.paid_at = t0 + timedelta(seconds=2)
            order.status = "paid"
            await s.commit()
        res2 = await process_adapt_web_event_outbox(bot=bot, event_id=r409_id, now=t0 + timedelta(seconds=10))
        assert res2 == {"claimed": 1, "sent": 1, "retried": 0, "failed": 0}
        assert tg.messages == []

        # 2) 403 wrong secret -> permanent fail + tech alert only (501).
        async with bot_factory() as s:
            r403 = await enqueue_adapt_web_event(
                s,
                event_type="subs.created",
                subscription_uuid="eeeeeeee-eeee-eeee-eeee-eeeeeeeeeee5",
                external_user_id="web_ord403",
                event_data={"subscription_uuid": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeee5", "external_user_id": "web_ord403"},
                now=t0,
            )
            await s.commit()
            r403_id = r403.id

        res403 = await process_adapt_web_event_outbox(
            bot=bot, event_id=r403_id, now=t0, bridge_secret="wrong-secret"
        )
        assert res403 == {"claimed": 1, "sent": 0, "retried": 0, "failed": 1}
        assert [int(m["chat_id"]) for m in tg.messages] == [501]
        # Must never be reclaimed on subsequent drain.
        assert (await process_adapt_web_event_outbox(bot=bot, event_id=r403_id, now=t0 + timedelta(hours=1)))["claimed"] == 0

        # 3) Expired `sending` lease from crashed worker -> reclaimed & delivered.
        async with bot_factory() as s:
            rlease = AdaptWebEventOutbox(
                event_type="subs.created",
                subscription_uuid="ffffffff-ffff-ffff-ffff-fffffffffff6",
                external_user_id="web_ordlease",
                payload_json=json.dumps({"subscription_uuid": "ffffffff-ffff-ffff-ffff-fffffffffff6", "external_user_id": "web_ordlease"}),
                status="sending",
                attempts=1,
                next_attempt_at=t0 - timedelta(minutes=5),
                lease_token="dead-worker-token",
                lease_expires_at=t0 - timedelta(seconds=5),
                created_at=t0 - timedelta(minutes=5),
            )
            s.add(rlease)
            await s.commit()
            rlease_id = rlease.id

        res_lease = await process_adapt_web_event_outbox(bot=bot, event_id=rlease_id, now=t0)
        assert res_lease == {"claimed": 1, "sent": 1, "retried": 0, "failed": 0}
        async with ws_factory() as s:
            order = await s.scalar(select(WebOrder).where(WebOrder.order_id == "ordlease"))
            assert order is not None and order.status == "delivered"

        # 4) Exhausting MAX_ATTEMPTS against closed port -> status='failed' + ops alert to ALL admins.
        tg.messages.clear()
        closed_port = _free_port()
        async with bot_factory() as s:
            rexh = AdaptWebEventOutbox(
                event_type="subs.created",
                subscription_uuid="12345678-1234-1234-1234-1234567890ab",
                external_user_id="web_ordexh",
                payload_json=json.dumps({"subscription_uuid": "12345678-1234-1234-1234-1234567890ab", "external_user_id": "web_ordexh"}),
                status="pending",
                attempts=MAX_ATTEMPTS - 1,
                next_attempt_at=t0,
                created_at=t0,
            )
            s.add(rexh)
            await s.commit()
            rexh_id = rexh.id

        res_exh = await process_adapt_web_event_outbox(
            bot=bot,
            event_id=rexh_id,
            now=t0,
            api_base_url=f"http://127.0.0.1:{closed_port}",
        )
        assert res_exh == {"claimed": 1, "sent": 0, "retried": 0, "failed": 1}
        assert sorted(int(m["chat_id"]) for m in tg.messages) == [501, 502]
        async with bot_factory() as s:
            row = await s.get(AdaptWebEventOutbox, rexh_id)
            assert row is not None and row.status == "failed" and row.attempts == MAX_ATTEMPTS
    finally:
        await bot.session.close()
        await tg.stop()
        await ws_runner.cleanup()
        await bot_engine.dispose()
        await ws_engine.dispose()


# ── 3. adapt-sub stale-on-error cache (real upstream + proxy TCP servers) ────


@pytest.mark.asyncio
async def test_adapt_sub_proxy_stale_cache_e2e_real_servers(monkeypatch):
    from bot.services import adapt_subscription_proxy as proxy_mod
    from bot.webhooks import handle_adapt_subscription_proxy

    t0 = 1_800_000_000.0
    clock = [t0]
    cache = proxy_mod.StaleSubscriptionCache(max_entries=16, max_stale_seconds=3600, clock=lambda: clock[0])
    upstream_port = _free_port()
    proxy_port = _free_port()

    state: dict[str, Any] = {
        "status": 200,
        "content_type": "application/json; charset=utf-8",
        "userinfo": f"upload=100; download=200; total=0; expire={int(t0 + 86400)}",
        "version": "v1",
        "hits": 0,
    }

    async def start_upstream() -> web.AppRunner:
        async def handle_sub(request: web.Request) -> web.Response:
            state["hits"] += 1
            if state["status"] != 200:
                return web.Response(status=state["status"], text="upstream error")
            headers = {}
            if state["userinfo"] is not None:
                headers["subscription-userinfo"] = state["userinfo"]
            if "text/html" in state["content_type"]:
                return web.Response(
                    status=200,
                    text="<html><body>ok</body></html>",
                    content_type="text/html",
                    headers=headers,
                )
            payload = [
                {
                    "remarks": f"NL-{state['version']}",
                    "outbounds": [{"protocol": "freedom", "tag": "direct"}],
                    "routing": {"rules": []},
                }
            ]
            return web.Response(
                status=200,
                text=json.dumps(payload),
                content_type="application/json",
                headers=headers,
            )

        app = web.Application()
        app.router.add_get("/sub/{uuid}", handle_sub)
        runner = web.AppRunner(app)
        await runner.setup()
        await web.TCPSite(runner, "127.0.0.1", upstream_port).start()
        return runner

    monkeypatch.setattr(proxy_mod, "_ADAPT_UPSTREAM_BASE", f"http://127.0.0.1:{upstream_port}/sub")
    monkeypatch.setattr(proxy_mod, "_STALE_CACHE", cache)
    monkeypatch.setattr(proxy_mod.settings, "adapt_subscription_base_url", "https://darimiru.xyz")
    monkeypatch.setattr(proxy_mod.settings, "subscription_base_url", "https://darimiru.ru")
    monkeypatch.setattr(proxy_mod.settings, "base_webhook_url", "")
    monkeypatch.setattr(proxy_mod.settings, "public_webstore_base_url", "")

    up_runner = await start_upstream()
    proxy_app = web.Application()
    proxy_app.router.add_get("/vpnbot/adapt-sub/{uuid}", handle_adapt_subscription_proxy)
    proxy_runner = web.AppRunner(proxy_app)
    await proxy_runner.setup()
    await web.TCPSite(proxy_runner, "127.0.0.1", proxy_port).start()

    sub_uuid = "8c3c5da9-d89a-4d05-90da-57108d6d56c6"
    base = f"http://127.0.0.1:{proxy_port}/vpnbot/adapt-sub/{sub_uuid}"
    hdr_dev1 = {"X-HWID": "dev-1", "User-Agent": "Happ/6.6"}

    try:
        async with aiohttp.ClientSession() as http:
            # 1) Initial MISS populates cache and injects direct routing.
            async with http.get(f"{base}?b=2&a=1", headers=hdr_dev1) as r:
                assert r.status == 200
                assert r.headers.get("X-Darimiru-Cache") == "MISS"
                data = await r.json()
                assert data[0]["remarks"] == "NL-v1"
                assert data[0]["routing"]["rules"][0]["domain"] == ["domain:darimiru.ru", "domain:darimiru.xyz"]
            assert state["hits"] == 1

            # 2) Second healthy call MUST still hit upstream first (never bypass HWID check).
            async with http.get(f"{base}?a=1&b=2", headers=hdr_dev1) as r:
                assert r.status == 200
                assert r.headers.get("X-Darimiru-Cache") == "MISS"
            assert state["hits"] == 2

            # 3) Upstream returns 503 -> STALE only for matching (uuid, hwid, ua, query).
            state["status"] = 503
            async with http.get(f"{base}?a=1&b=2", headers=hdr_dev1) as r:
                assert r.status == 200
                assert r.headers.get("X-Darimiru-Cache") == "STALE"
                assert r.headers.get("Cache-Control") == "no-cache"
                assert (await r.json())[0]["remarks"] == "NL-v1"
            assert state["hits"] == 3

            async with http.get(f"{base}?a=1&b=2", headers={"X-HWID": "dev-2", "User-Agent": "Happ/6.6"}) as r:
                assert r.status == 503
            async with http.get(f"{base}?a=1&b=2", headers={"User-Agent": "Happ/6.6"}) as r:
                assert r.status == 503
            async with http.get(f"{base}?a=1&b=2", headers={"X-HWID": "dev-1", "User-Agent": "v2raytun/1.0"}) as r:
                assert r.status == 503
            async with http.get(f"{base}?a=9", headers=hdr_dev1) as r:
                assert r.status == 503

            # 4) Upstream TCP server stopped -> STALE for dev-1, 502 for dev-2.
            await up_runner.cleanup()
            up_runner = None
            async with http.get(f"{base}?a=1&b=2", headers=hdr_dev1) as r:
                assert r.status == 200
                assert r.headers.get("X-Darimiru-Cache") == "STALE"
            async with http.get(f"{base}?a=1&b=2", headers={"X-HWID": "dev-2", "User-Agent": "Happ/6.6"}) as r:
                assert r.status == 502

            # 5) Upstream returns with v2 -> fresh MISS replaces stale copy.
            state["status"] = 200
            state["version"] = "v2"
            up_runner = await start_upstream()
            async with http.get(f"{base}?a=1&b=2", headers=hdr_dev1) as r:
                assert r.status == 200
                assert r.headers.get("X-Darimiru-Cache") == "MISS"
                assert (await r.json())[0]["remarks"] == "NL-v2"

            # 6) Max stale age exceeded -> 503.
            clock[0] += 3601.0
            state["status"] = 503
            async with http.get(f"{base}?a=1&b=2", headers=hdr_dev1) as r:
                assert r.status == 503

            # 7) Revocation (404) immediately evicts cached entry.
            state["status"] = 200
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 200 and r.headers.get("X-Darimiru-Cache") == "MISS"
            state["status"] = 404
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 404
            state["status"] = 503
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 503

            # 8) Exhausted quota (total > 0 and upload+download >= total) -> not served stale.
            state["status"] = 200
            state["userinfo"] = f"upload=400; download=600; total=1000; expire={int(clock[0] + 86400)}"
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 200 and r.headers.get("X-Darimiru-Cache") == "BYPASS"
            state["status"] = 503
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 503

            # 9) Missing subscription-userinfo -> BYPASS and not served stale.
            state["status"] = 200
            state["userinfo"] = None
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 200 and r.headers.get("X-Darimiru-Cache") == "BYPASS"
            state["status"] = 503
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 503

            # 10) Expired timestamp during outage -> not served stale.
            state["status"] = 200
            state["userinfo"] = f"upload=0; download=0; total=0; expire={int(clock[0] + 100)}"
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 200 and r.headers.get("X-Darimiru-Cache") == "MISS"
            clock[0] += 101.0
            state["status"] = 503
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 503

            # 11) text/html is never cached.
            state["status"] = 200
            state["content_type"] = "text/html"
            state["userinfo"] = f"upload=0; download=0; total=0; expire={int(clock[0] + 86400)}"
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 200
                assert "X-Darimiru-Cache" not in r.headers
            state["status"] = 503
            async with http.get(base, headers=hdr_dev1) as r:
                assert r.status == 503
    finally:
        await proxy_runner.cleanup()
        if up_runner is not None:
            await up_runner.cleanup()


def test_stale_subscription_cache_lru_and_gzip_compression():
    from bot.services.adapt_subscription_proxy import StaleSubscriptionCache

    t0 = 1_800_000_000.0
    cache = StaleSubscriptionCache(max_entries=2, max_stale_seconds=3600, clock=lambda: t0)
    raw = json.dumps([{"outbounds": [{"protocol": "vless", "tag": f"node-{i}"}]} for i in range(4000)]).encode("utf-8")
    headers = {
        "content-type": "application/json",
        "subscription-userinfo": f"upload=0; download=10; total=0; expire={int(t0 + 3600)}",
    }
    assert cache.store(adapt_uuid="u1", hwid="h1", user_agent="ua", query_items=[], body=raw, headers=headers) is True
    assert cache.store(adapt_uuid="u2", hwid="h1", user_agent="ua", query_items=[], body=raw, headers=headers) is True
    assert cache.store(adapt_uuid="u3", hwid="h1", user_agent="ua", query_items=[], body=raw, headers=headers) is True
    assert len(cache) == 2
    assert cache.get_if_valid(adapt_uuid="u1", hwid="h1", user_agent="ua", query_items=[]) is None
    hit = cache.get_if_valid(adapt_uuid="u3", hwid="h1", user_agent="ua", query_items=[])
    assert hit is not None and hit[0] == raw
    compressed_len = len(next(iter(cache._entries.values())).compressed_body)
    assert compressed_len * 10 < len(raw)


# ── 4. Deploy runner wait_health 60s default timeout ─────────────────────────


def test_host_wait_health_default_60s_handles_slow_cold_start_and_times_out(monkeypatch, tmp_path):
    from scripts import darimiru_deploy_runner as runner_mod
    from scripts.darimiru_deploy_safety import SafetyError

    now = [0.0]

    def fake_sleep(seconds: float) -> None:
        now[0] += float(seconds)

    monkeypatch.setattr(runner_mod.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(runner_mod.time, "sleep", fake_sleep)

    app_root = tmp_path / "opt" / "darimiru"
    app_root.mkdir(parents=True)
    host = runner_mod.Host(app_root, sys.executable, "darimiru_bot", "webstore-darimiru.service")
    assert host.DEFAULT_HEALTH_TIMEOUT_SECONDS == 60

    def succeed_at_45(_kind, require_status=True):
        if now[0] < 45.0:
            raise RuntimeError("still loading SentenceTransformer")

    monkeypatch.setattr(host, "health", succeed_at_45)
    host.wait_health("bot")
    assert now[0] == 45.0

    now[0] = 0.0

    def always_fail(_kind, require_status=True):
        raise RuntimeError("never ready")

    monkeypatch.setattr(host, "health", always_fail)
    with pytest.raises(SafetyError, match="bot: health checks did not pass"):
        host.wait_health("bot")
    assert now[0] == 60.0


@pytest.mark.asyncio
async def test_adapt_sub_proxy_stale_cache_serves_stale_on_real_socket_timeout(monkeypatch):
    from bot.services import adapt_subscription_proxy as proxy_mod
    from bot.webhooks import handle_adapt_subscription_proxy

    t0 = 1_800_000_000.0
    cache = proxy_mod.StaleSubscriptionCache(max_entries=8, max_stale_seconds=3600, clock=lambda: t0)
    upstream_port = _free_port()
    proxy_port = _free_port()
    stall = [False]
    release_stall = asyncio.Event()

    async def handle_sub(_request: web.Request) -> web.Response:
        if stall[0]:
            await release_stall.wait()
        return web.Response(
            status=200,
            text=json.dumps([{"remarks": "cached-before-stall"}]),
            content_type="application/json",
            headers={"subscription-userinfo": f"upload=0; download=0; total=0; expire={int(t0 + 3600)}"},
        )

    up_app = web.Application()
    up_app.router.add_get("/sub/{uuid}", handle_sub)
    up_runner = web.AppRunner(up_app)
    await up_runner.setup()
    await web.TCPSite(up_runner, "127.0.0.1", upstream_port).start()

    proxy_app = web.Application()
    proxy_app.router.add_get("/vpnbot/adapt-sub/{uuid}", handle_adapt_subscription_proxy)
    proxy_runner = web.AppRunner(proxy_app)
    await proxy_runner.setup()
    await web.TCPSite(proxy_runner, "127.0.0.1", proxy_port).start()

    monkeypatch.setattr(proxy_mod, "_ADAPT_UPSTREAM_BASE", f"http://127.0.0.1:{upstream_port}/sub")
    monkeypatch.setattr(proxy_mod, "_STALE_CACHE", cache)
    monkeypatch.setattr(proxy_mod, "_TIMEOUT", aiohttp.ClientTimeout(total=0.25, sock_read=0.15))

    url = f"http://127.0.0.1:{proxy_port}/vpnbot/adapt-sub/8c3c5da9-d89a-4d05-90da-57108d6d56c6"
    try:
        async with aiohttp.ClientSession() as http:
            async with http.get(url, headers={"X-HWID": "dev-timeout", "User-Agent": "Happ/6.6"}) as r:
                assert r.status == 200 and r.headers.get("X-Darimiru-Cache") == "MISS"

            stall[0] = True
            async with http.get(url, headers={"X-HWID": "dev-timeout", "User-Agent": "Happ/6.6"}) as r:
                assert r.status == 200
                assert r.headers.get("X-Darimiru-Cache") == "STALE"
                assert (await r.json())[0]["remarks"] == "cached-before-stall"
    finally:
        release_stall.set()
        await proxy_runner.cleanup()
        await up_runner.cleanup()


@pytest.mark.asyncio
async def test_scheduler_alert_channels_and_outbox_job_registered(monkeypatch):
    from bot.config import settings as bot_settings
    from bot.services import scheduler
    from bot.services.adapt_api import AdaptAPIError
    from bot.services.vhq_partner_api import VHQPartnerAPIError

    calls: list[dict[str, Any]] = []

    async def record_issue(_bot, **kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(scheduler, "notify_admins_issue", record_issue)
    monkeypatch.setattr(bot_settings, "webstore_public_enabled", True)
    monkeypatch.setattr(bot_settings, "vhq_partner_api_key", "vhq-key")
    monkeypatch.setattr(bot_settings, "adapt_min_balance", 10.0)
    monkeypatch.setattr(bot_settings, "webstore_bridge_secret", "bridge-secret")

    class _FakeVhq:
        def __init__(self, **_kw):
            pass

        async def get_balance(self):
            raise VHQPartnerAPIError("down", status=502)

    monkeypatch.setattr(scheduler, "VHQPartnerAPI", _FakeVhq)
    await scheduler.check_vhq_balance(object())
    assert calls[-1]["channel"] == "tech"
    assert calls[-1]["dedupe_key"] == "vhq_balance_err:502"

    class _FakeVhqLow(_FakeVhq):
        async def get_balance(self):
            return {"balance": 50.0, "currency": "RUB"}

    monkeypatch.setattr(scheduler, "VHQPartnerAPI", _FakeVhqLow)
    await scheduler.check_vhq_balance(object())
    assert calls[-1].get("channel", "ops") == "ops"

    class _FakeAdapt:
        enabled = True

        async def get_balance(self):
            raise AdaptAPIError("timeout", status=504)

    monkeypatch.setattr(scheduler, "AdaptAPI", _FakeAdapt)
    await scheduler.check_adapt_balance(object())
    assert calls[-1]["channel"] == "tech"
    assert calls[-1]["dedupe_key"] == "adapt_balance_err:504"

    class _FakeAdaptLow(_FakeAdapt):
        async def get_balance(self):
            return {"balance": 2.0, "currency": "USD"}

    monkeypatch.setattr(scheduler, "AdaptAPI", _FakeAdaptLow)
    await scheduler.check_adapt_balance(object())
    assert calls[-1].get("channel", "ops") == "ops"

    # Verify setup_scheduler registers the 30s outbox drain job without starting a real loop.
    added_jobs: dict[str, tuple[tuple[Any, ...], dict[str, Any]]] = {}

    class _FakeScheduler:
        running = False

        def add_job(self, *args, **kwargs):
            added_jobs[kwargs["id"]] = (args, kwargs)

        def start(self):
            self.running = True

    monkeypatch.setattr(scheduler, "scheduler", None)
    monkeypatch.setattr(scheduler, "AsyncIOScheduler", _FakeScheduler)
    scheduler.setup_scheduler(object())
    assert "process_adapt_web_event_outbox" in added_jobs
    job_args, job_kwargs = added_jobs["process_adapt_web_event_outbox"]
    assert job_args[0] is scheduler.process_adapt_web_event_outbox
    assert job_args[1] == "interval"
    assert job_kwargs["seconds"] == 30


@pytest.mark.asyncio
async def test_support_only_specialist_receives_only_tickets_and_feedback_e2e(tmp_path, monkeypatch):
    """Support-only admins (in ADMIN_IDS + SUPPORT_ONLY_NOTIFICATION_IDS) and pure
    SUPPORT_AGENT_IDS accounts receive ONLY user support tickets & feedback, never
    payments, low balances, daily backups, or technical alerts, while keeping `/admin`
    access when listed in ADMIN_IDS.
    """
    from bot.config import settings as bot_settings
    from bot.handlers import start as start_handler
    from bot.models import Base as BotBase
    from bot.services import backup_service, notifications
    from bot.services.alert_routing import AlertDeduplicator
    from webstore import alerts as ws_alerts
    from webstore import database as ws_db
    from webstore import notification_outbox as ws_outbox
    from webstore import routes as ws_routes
    from webstore.config import settings as ws_settings
    from webstore.models import Base as WsBase, SupportTicket, WebOrder

    ivan, denis, arisha, pure_support = 1001, 1002, 1003, 1004
    tg = _FakeTelegramServer()
    base_url = await tg.start()
    bot = tg.make_aiogram_bot()

    bot_db_path = tmp_path / "darimiru_bot.db"
    bot_engine, bot_factory = await _make_wal_session_factory(bot_db_path, BotBase)
    ws_engine, ws_factory = await _make_wal_session_factory(tmp_path / "webstore.db", WsBase)

    monkeypatch.setenv("TELEGRAM_API_BASE_URL", base_url)
    monkeypatch.setattr(bot_settings, "admin_ids", [ivan, denis, arisha])
    monkeypatch.setattr(bot_settings, "owner_ids", [ivan, denis, arisha])
    monkeypatch.setattr(bot_settings, "support_agent_ids", [ivan, denis, arisha, pure_support])
    monkeypatch.setattr(bot_settings, "support_only_notification_ids", [arisha])
    monkeypatch.setattr(bot_settings, "tech_alert_ids", [ivan])
    monkeypatch.setattr(bot_settings, "database_url", f"sqlite+aiosqlite:///{bot_db_path}")
    monkeypatch.setattr(bot_settings, "backup_dir", str(tmp_path / "backups"))
    monkeypatch.setattr(bot_settings, "backup_extra_sqlite_dbs", "")

    monkeypatch.setattr(ws_settings, "admin_bot_token", "999888:REAL_TEST_TOKEN_ABCDEFGHIJKLMNOP")
    monkeypatch.setattr(ws_settings, "telegram_proxy", "")
    monkeypatch.setattr(ws_settings, "admin_ids", [ivan, denis, arisha])
    monkeypatch.setattr(ws_settings, "owner_ids", [ivan, denis, arisha])
    monkeypatch.setattr(ws_settings, "support_agent_ids", [ivan, denis, arisha, pure_support])
    monkeypatch.setattr(ws_settings, "support_only_notification_ids", [arisha])
    monkeypatch.setattr(ws_settings, "tech_alert_ids", [ivan])

    monkeypatch.setattr("bot.database.async_session", bot_factory)
    monkeypatch.setattr(start_handler, "async_session", bot_factory)
    monkeypatch.setattr(ws_db, "async_session", ws_factory)
    monkeypatch.setattr(ws_outbox, "async_session", ws_factory)
    monkeypatch.setattr(ws_routes, "async_session", ws_factory)

    # Arisha keeps admin panel/profile lookup access; pure_support does not.
    assert bot_settings.is_admin(arisha) is True
    assert bot_settings.is_admin(pure_support) is False

    deduper = AlertDeduplicator(default_cooldown_seconds=600.0, clock=lambda: 100.0)

    try:
        # 1) Bot payment -> [ivan, denis] only.
        tg.messages.clear()
        await notifications.notify_admins_payment(
            bot,
            telegram_id=55555,
            full_name="Клиент",
            username="buyer",
            amount_rub=125.0,
            tariff_label="Базовый 30 дн",
            method="YooKassa",
            platform="ios",
        )
        assert sorted(int(m["chat_id"]) for m in tg.messages) == [ivan, denis]

        # 2) Bot low-balance / ops issue + notify_staff_text -> [ivan, denis] only.
        tg.messages.clear()
        await notifications.notify_admins_issue(
            bot,
            title="Низкий баланс Adapt",
            details=["Текущий баланс: 1.00 USD"],
            channel="ops",
            deduplicator=deduper,
        )
        assert sorted(int(m["chat_id"]) for m in tg.messages) == [ivan, denis]

        tg.messages.clear()
        await notifications.notify_staff_text(bot, "Операционное сообщение")
        assert sorted(int(m["chat_id"]) for m in tg.messages) == [ivan, denis]

        # 3) Bot tech alert & webstore error alert -> [ivan] only (and [ivan, denis] when TECH_ALERT_IDS empty).
        tg.messages.clear()
        await notifications.notify_admins_issue(
            bot,
            title="Ошибка API",
            details=["timeout"],
            channel="tech",
            deduplicator=deduper,
        )
        assert [int(m["chat_id"]) for m in tg.messages] == [ivan]

        tg.messages.clear()
        await ws_alerts.notify_webstore_error("500 boom", dedupe_key="t1", deduplicator=deduper)
        assert [int(m["chat_id"]) for m in tg.messages] == [ivan]

        # 4) Daily DB backup -> real .gz archive uploaded via sendDocument to [ivan, denis] ONLY.
        tg.messages.clear()
        await backup_service.create_and_send_backup(bot)
        assert sorted(int(m["chat_id"]) for m in tg.messages) == [ivan, denis]

        # 5) Webstore payment & delivery notifications -> [ivan, denis] ONLY.
        tg.messages.clear()
        order = WebOrder(
            order_id="ord_routing_1",
            profile_token="prof_r1",
            tariff_key="basic_30",
            tariff_label="Базовый • 30 дн",
            days=30,
            amount_rub=125,
            original_amount_rub=125,
            contact="buyer@example.com",
            status="paid",
        )
        await ws_routes._notify_admins_webstore(order, "paid", user_info={})
        assert await ws_outbox.process_notification_outbox() == 2
        assert sorted(int(m["chat_id"]) for m in tg.messages) == [ivan, denis]

        # 6) Webstore support ticket & new message -> ALL including arisha & pure_support.
        ticket = SupportTicket(
            token="tick_1234567890abcdef",
            client_contact="help@example.com",
            client_messenger="telegram",
        )
        tg.messages.clear()
        await ws_routes._notify_support_agents(ticket, "Не работает VPN")
        assert sorted(int(m["chat_id"]) for m in tg.messages) == [ivan, denis, arisha, pure_support]

        tg.messages.clear()
        await ws_routes._notify_support_agents_message(ticket, "Приложил скрин")
        assert sorted(int(m["chat_id"]) for m in tg.messages) == [ivan, denis, arisha, pure_support]

        # 7) Bot user feedback -> ALL including arisha & pure_support.
        feedback_recipients = await start_handler._get_feedback_admin_ids()
        assert sorted(feedback_recipients) == [ivan, denis, arisha, pure_support]
    finally:
        await bot.session.close()
        await tg.stop()
        await bot_engine.dispose()
        await ws_engine.dispose()
