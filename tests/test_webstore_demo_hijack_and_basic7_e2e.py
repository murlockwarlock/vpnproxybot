"""Real-IO end-to-end tests for webstore demo auto-conversion and paid `basic_7` lifecycle.

Exercises real local `aiohttp` TCP servers for both the Webstore HTTP API and
the Adapt Group API against a real file-backed WAL SQLite `webstore.db` with
real `WebSession` authentication cookies and real `attempt_fulfill_order` /
`retry_paid_web_orders` execution.
"""

from __future__ import annotations

from datetime import datetime, timedelta
import hashlib
import socket
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import uuid
from unittest.mock import AsyncMock

import aiohttp
from aiohttp import web
import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

PLAN_BASIC_7 = "00cce2fe-ee55-4c0d-8bfa-9e6e47cd99a4"  # shared with ADAPT_DEMO_PLAN_UUID in prod
PLAN_BASIC_14 = "565b7701-d817-421e-a9da-5c2413c48dcb"
PLAN_BASIC_30 = "c4437e26-93b2-47ee-a921-12d78782e1d9"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _make_wal_webstore_db(db_path: Path):
    from webstore.models import Base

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
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class _FakeAdaptServer:
    """Real local HTTP server implementing Adapt Group API endpoints."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.plans: dict[str, dict[str, Any]] = {
            PLAN_BASIC_7: {"uuid": PLAN_BASIC_7, "name": "Базовый 1-7 7 дней", "days": 7, "price_usd": "0.07", "devices": 1, "is_trial": False, "is_active": True},
            PLAN_BASIC_14: {"uuid": PLAN_BASIC_14, "name": "Премиум 3-19 15 дней", "days": 15, "price_usd": "0.18", "devices": 3, "is_trial": False, "is_active": True},
            PLAN_BASIC_30: {"uuid": PLAN_BASIC_30, "name": "Базовый 1-31 31 день", "days": 31, "price_usd": "0.31", "devices": 1, "is_trial": False, "is_active": True},
        }
        self.subs: dict[str, dict[str, Any]] = {}
        self.runner: web.AppRunner | None = None
        self.base_url: str = ""

    def seed_sub(self, sub_uuid: str, plan_uuid: str, end_date: datetime, *, external_user_id: str = "web_seed") -> None:
        plan = self.plans[plan_uuid]
        self.subs[sub_uuid] = {
            "success": True,
            "subscription_uuid": sub_uuid,
            "uuid": sub_uuid,
            "subscription_url": f"https://network-api.adaptgroup.app/sub/{sub_uuid}",
            "plan_uuid": plan_uuid,
            "external_user_id": external_user_id,
            "devices": plan["devices"],
            "days": plan["days"],
            "end_date": end_date.isoformat(),
            "is_active": end_date > datetime.utcnow(),
            "is_frozen": False,
        }

    async def start(self) -> str:
        async def handle_plans(request: web.Request) -> web.Response:
            body = await request.json()
            self.calls.append(("/plans/list", body))
            return web.json_response({"success": True, "plans": list(self.plans.values())})

        async def handle_status(request: web.Request) -> web.Response:
            body = await request.json()
            self.calls.append(("/subs/status", body))
            sub = self.subs.get(body.get("subscription_uuid", ""))
            if not sub:
                return web.json_response({"detail": "not found"}, status=404)
            return web.json_response(sub)

        async def handle_create(request: web.Request) -> web.Response:
            body = await request.json()
            self.calls.append(("/subs/create", body))
            plan_uuid = body["plan_uuid"]
            plan = self.plans[plan_uuid]
            new_uuid = str(uuid.uuid4())
            end_dt = datetime.utcnow() + timedelta(days=plan["days"])
            self.seed_sub(new_uuid, plan_uuid, end_dt, external_user_id=body.get("external_user_id", ""))
            return web.json_response(self.subs[new_uuid])

        async def handle_renew(request: web.Request) -> web.Response:
            body = await request.json()
            self.calls.append(("/subs/renew", body))
            sub_uuid = body["subscription_uuid"]
            sub = self.subs[sub_uuid]
            plan = self.plans[sub["plan_uuid"]]
            cur_end = datetime.fromisoformat(sub["end_date"])
            base = cur_end if cur_end > datetime.utcnow() else datetime.utcnow()
            new_end = base + timedelta(days=plan["days"])
            sub["end_date"] = new_end.isoformat()
            sub["is_active"] = True
            return web.json_response(sub)

        async def handle_renew_custom(request: web.Request) -> web.Response:
            body = await request.json()
            self.calls.append(("/subs/renew/custom", body))
            sub_uuid = body["subscription_uuid"]
            sub = self.subs[sub_uuid]
            new_end = datetime.utcnow() + timedelta(days=int(body["custom_days"]))
            sub["end_date"] = new_end.isoformat()
            sub["is_active"] = True
            return web.json_response(sub)

        async def handle_upgrade(request: web.Request) -> web.Response:
            body = await request.json()
            self.calls.append(("/subs/upgrade", body))
            sub_uuid = body["subscription_uuid"]
            new_plan_uuid = body["new_plan_uuid"]
            sub = self.subs[sub_uuid]
            if sub["plan_uuid"] == new_plan_uuid:
                return web.json_response({"detail": "Same plan upgrade not allowed"}, status=400)
            plan = self.plans[new_plan_uuid]
            sub["plan_uuid"] = new_plan_uuid
            sub["devices"] = plan["devices"]
            sub["days"] = plan["days"]
            sub["end_date"] = (datetime.utcnow() + timedelta(days=plan["days"])).isoformat()
            sub["is_active"] = True
            return web.json_response(sub)

        app = web.Application()
        app.router.add_post("/plans/list", handle_plans)
        app.router.add_post("/subs/status", handle_status)
        app.router.add_post("/subs/create", handle_create)
        app.router.add_post("/subs/renew", handle_renew)
        app.router.add_post("/subs/renew/custom", handle_renew_custom)
        app.router.add_post("/subs/upgrade", handle_upgrade)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        port = _free_port()
        await web.TCPSite(self.runner, "127.0.0.1", port).start()
        self.base_url = f"http://127.0.0.1:{port}"
        return self.base_url

    async def stop(self) -> None:
        if self.runner is not None:
            await self.runner.cleanup()
            self.runner = None

    def mutating_calls(self) -> list[tuple[str, dict[str, Any]]]:
        return [c for c in self.calls if c[0] in ("/subs/create", "/subs/renew", "/subs/renew/custom", "/subs/upgrade")]


class _FakeYooKassaModule:
    class Configuration:
        account_id = ""
        secret_key = ""

    class Payment:
        @staticmethod
        def create(_payload, _idem_key=None):
            return SimpleNamespace(
                id=f"yk_{uuid.uuid4().hex[:12]}",
                confirmation=SimpleNamespace(confirmation_url="https://yookassa.test/pay"),
            )


def _store_catalog() -> list[dict[str, Any]]:
    return [
        {
            "key": "basic_7",
            "label": "Базовый • 7 дн • 1📱• 7 Гб⚡️",
            "days": 7,
            "price_rub": 45,
            "provider": "adapt",
            "adapt_plan_uuid": PLAN_BASIC_7,
            "adapt_cost_price_usd": 0.07,
            "device_limit": 1,
        },
        {
            "key": "basic_14_17",
            "label": "Базовый • 14 дн • 3📱• 18 Гб⚡️",
            "days": 14,
            "price_rub": 90,
            "provider": "adapt",
            "adapt_plan_uuid": PLAN_BASIC_14,
            "adapt_cost_price_usd": 0.18,
            "device_limit": 3,
        },
        {
            "key": "basic_30",
            "label": "Базовый • 30 дн • 1📱• 31 Гб⚡️",
            "days": 30,
            "price_rub": 125,
            "provider": "adapt",
            "adapt_plan_uuid": PLAN_BASIC_30,
            "adapt_cost_price_usd": 0.31,
            "device_limit": 1,
        },
    ]


async def _setup_live_env(tmp_path: Path, monkeypatch):
    from bot.config import settings as bot_settings
    from webstore import database as ws_db
    from webstore import routes as ws_routes
    from webstore import scheduler as ws_sched
    from webstore.config import settings as ws_settings

    engine, factory = await _make_wal_webstore_db(tmp_path / "webstore.db")
    adapt = _FakeAdaptServer()
    adapt_url = await adapt.start()

    catalog = _store_catalog()
    by_key = {t["key"]: t for t in catalog}
    by_uuid = {t["adapt_plan_uuid"]: t for t in catalog}

    monkeypatch.setenv("ADAPT_BASE_URL", adapt_url)
    monkeypatch.setenv("ADAPT_API_ID", "12")
    monkeypatch.setenv("ADAPT_API_KEY", "test-adapt-key")
    monkeypatch.setenv("ADAPT_PROXY", "none")

    monkeypatch.setattr(ws_db, "async_session", factory)
    monkeypatch.setattr(ws_routes, "async_session", factory)
    monkeypatch.setattr(ws_sched, "async_session", factory)
    monkeypatch.setattr(ws_routes, "get_store_tariffs", lambda: catalog)
    monkeypatch.setattr(ws_routes, "get_store_tariffs_by_key", lambda: by_key)
    monkeypatch.setattr(ws_routes, "get_adapt_plan_metadata_by_uuid", lambda u: by_uuid.get(str(u or "").strip()))
    monkeypatch.setattr(ws_routes, "get_adapt_plan_metadata_by_key", lambda k: by_key.get(str(k or "").strip()))
    monkeypatch.setattr(ws_settings, "database_path", str(tmp_path / "webstore.db"))

    monkeypatch.setattr(ws_settings, "adapt_demo_plan_uuid", PLAN_BASIC_7)
    monkeypatch.setattr(bot_settings, "adapt_demo_plan_uuid", PLAN_BASIC_7)
    monkeypatch.setattr(ws_settings, "yookassa_shop_id", "shop")
    monkeypatch.setattr(ws_settings, "yookassa_secret_key", "secret")
    monkeypatch.setattr(ws_settings, "bot_db_path", "")
    monkeypatch.setattr(ws_settings, "admin_bot_token", "")
    monkeypatch.setattr(ws_settings, "cashback_enabled", False)
    monkeypatch.setattr(ws_settings, "subscription_base_url", "https://darimiru.ru")
    monkeypatch.setattr(bot_settings, "adapt_subscription_base_url", "https://darimiru.xyz")
    monkeypatch.setitem(sys.modules, "yookassa", _FakeYooKassaModule())

    monkeypatch.setattr(ws_routes, "_sync_bot_db_subscription_on_fulfillment", lambda _o: None)
    monkeypatch.setattr(ws_routes, "_notify_bot_order_delivered", AsyncMock(return_value={"delivered": False}))
    monkeypatch.setattr(ws_routes, "_notify_admins_webstore", AsyncMock())
    monkeypatch.setattr(ws_routes, "_notify_linked_webstore_user", AsyncMock())
    monkeypatch.setattr(ws_routes, "_sync_referral_credit_for_order", AsyncMock())

    app = web.Application()
    app.router.add_post("/api/store/order", ws_routes.handle_create_order)
    app.router.add_post("/api/store/quick-renew-lookup", ws_routes.handle_quick_renew_lookup)
    app.router.add_get("/api/store/profile-orders", ws_routes.handle_profile_orders)
    ws_runner = web.AppRunner(app)
    await ws_runner.setup()
    ws_port = _free_port()
    await web.TCPSite(ws_runner, "127.0.0.1", ws_port).start()
    return engine, factory, adapt, ws_runner, f"http://127.0.0.1:{ws_port}"


async def _create_auth_cookie(factory, profile_token: str) -> dict[str, str]:
    from webstore.models import WebSession
    from webstore.routes import _AUTH_COOKIE

    raw_cookie = f"sess_{uuid.uuid4().hex}"
    async with factory() as session:
        session.add(
            WebSession(
                token_hash=hashlib.sha256(raw_cookie.encode()).hexdigest(),
                profile_token=profile_token,
                method="password",
                expires_at=datetime.utcnow() + timedelta(days=7),
            )
        )
        await session.commit()
    return {_AUTH_COOKIE: raw_cookie}


async def _mark_paid_and_fulfill(factory, order_id: str):
    from webstore.models import WebOrder
    from webstore.routes import attempt_fulfill_order

    async with factory() as session:
        order = await session.scalar(select(WebOrder).where(WebOrder.order_id == order_id))
        assert order is not None
        order.status = "paid"
        order.paid_at = datetime.utcnow()
        await session.commit()
        await attempt_fulfill_order(session, order)
        await session.refresh(order)
        return order


@pytest.mark.asyncio
async def test_returning_customer_expired_paid_plus_old_demo_buys_basic7_and_basic30_e2e(tmp_path, monkeypatch):
    """Exact reproduction of prod web#297: old demo + expired paid sub must NOT hijack new orders."""
    from webstore.models import WebOrder
    from webstore.scheduler import retry_paid_web_orders

    engine, factory, adapt, ws_runner, ws_url = await _setup_live_env(tmp_path, monkeypatch)
    profile = "prof_returning_web297"
    old_uuid = "3e804411-f932-478b-945d-fcbfd01dee49"
    adapt.seed_sub(old_uuid, PLAN_BASIC_14, datetime.utcnow() - timedelta(hours=3), external_user_id="web_demo_old")

    async with factory() as s:
        s.add_all(
            [
                WebOrder(
                    order_id="demo_old",
                    profile_token=profile,
                    tariff_key="demo",
                    tariff_label="Демо-доступ 7 дн.",
                    days=7,
                    amount_rub=0,
                    original_amount_rub=0,
                    contact="returning@example.com",
                    status="demo",
                    marzban_username=f"adapt_{old_uuid}",
                    subscription_url=f"https://darimiru.xyz/vpnbot/adapt-sub/{old_uuid}",
                    access_expires_at=datetime.utcnow() - timedelta(days=90),
                ),
                WebOrder(
                    order_id="paid_expired",
                    profile_token=profile,
                    tariff_key="basic_14_17",
                    tariff_label="Базовый • 14 дн • 3📱• 18 Гб⚡️",
                    days=14,
                    amount_rub=90,
                    original_amount_rub=90,
                    contact="returning@example.com",
                    status="delivered",
                    purchase_action="renew",
                    target_order_id=f"uuid:{old_uuid}",
                    marzban_username=f"adapt_{old_uuid}",
                    subscription_url=f"https://darimiru.xyz/vpnbot/adapt-sub/{old_uuid}",
                    paid_at=datetime.utcnow() - timedelta(days=14, hours=3),
                    delivered_at=datetime.utcnow() - timedelta(days=14, hours=3),
                    access_expires_at=datetime.utcnow() - timedelta(hours=3),
                ),
            ]
        )
        await s.commit()

    cookies = await _create_auth_cookie(factory, profile)
    try:
        async with aiohttp.ClientSession(cookies=cookies) as http:
            # 1) Buy `basic_7` (same plan UUID as demo!) via `/buy` (`new`).
            async with http.post(
                f"{ws_url}/api/store/order",
                json={"tariff_key": "basic_7", "purchase_action": "new", "contact": "returning@example.com"},
            ) as resp:
                assert resp.status == 200, await resp.text()
                data = await resp.json()
            order_b7 = await _mark_paid_and_fulfill(factory, data["order_id"])
            assert order_b7.status == "delivered"
            assert order_b7.purchase_action == "new"
            assert order_b7.target_order_id is None
            assert order_b7.marzban_username != f"adapt_{old_uuid}"
            assert order_b7.failure_code is None
            assert len(adapt.mutating_calls()) == 1
            assert adapt.mutating_calls()[0][0] == "/subs/create"
            assert adapt.mutating_calls()[0][1]["plan_uuid"] == PLAN_BASIC_7

            # Scheduler retry must NOT double-charge or mutate delivered order.
            await retry_paid_web_orders()
            assert len(adapt.mutating_calls()) == 1

            # 2) Also verify a `basic_30` `new` order stays `new` (never hijacks old_uuid).
            async with http.post(
                f"{ws_url}/api/store/order",
                json={"tariff_key": "basic_30", "purchase_action": "new", "contact": "returning@example.com"},
            ) as resp:
                assert resp.status == 200, await resp.text()
                data30 = await resp.json()
            order_b30 = await _mark_paid_and_fulfill(factory, data30["order_id"])
            assert order_b30.status == "delivered"
            assert order_b30.purchase_action == "new"
            assert order_b30.target_order_id is None
            assert len(adapt.mutating_calls()) == 2
            assert adapt.mutating_calls()[1][0] == "/subs/create"
            assert adapt.mutating_calls()[1][1]["plan_uuid"] == PLAN_BASIC_30
    finally:
        await ws_runner.cleanup()
        await adapt.stop()
        await engine.dispose()


@pytest.mark.asyncio
async def test_paid_basic7_profile_quick_renew_and_fulfillment_e2e(tmp_path, monkeypatch):
    """A paid `basic_7` sub sharing ADAPT_DEMO_PLAN_UUID must NOT be marked trial and must renew cleanly."""
    from webstore.models import WebOrder

    engine, factory, adapt, ws_runner, ws_url = await _setup_live_env(tmp_path, monkeypatch)
    profile = "prof_paid_basic7"
    sub_uuid = "8138c418-e1d1-4163-bd71-9ecc3453fd16"
    orig_exp = datetime.utcnow() + timedelta(days=5)
    adapt.seed_sub(sub_uuid, PLAN_BASIC_7, orig_exp, external_user_id="web_paid_b7")

    async with factory() as s:
        s.add(
            WebOrder(
                order_id="paid_b7_order",
                profile_token=profile,
                tariff_key="basic_7",
                tariff_label="Базовый • 7 дн • 1📱• 7 Гб⚡️",
                days=7,
                amount_rub=45,
                original_amount_rub=45,
                contact="b7@example.com",
                status="delivered",
                purchase_action="new",
                marzban_username=f"adapt_{sub_uuid}",
                subscription_url=f"https://darimiru.xyz/vpnbot/adapt-sub/{sub_uuid}",
                paid_at=datetime.utcnow() - timedelta(days=2),
                delivered_at=datetime.utcnow() - timedelta(days=2),
                access_expires_at=orig_exp,
            )
        )
        await s.commit()

    cookies = await _create_auth_cookie(factory, profile)
    try:
        async with aiohttp.ClientSession(cookies=cookies) as http:
            # 1) Profile API must NOT flag paid basic_7 as trial.
            async with http.get(f"{ws_url}/api/store/profile-orders") as resp:
                assert resp.status == 200
                prof_data = await resp.json()
            orders = prof_data["orders"]
            assert len(orders) == 1
            assert orders[0]["is_trial"] is False

            # 2) Quick Renew lookup must show real plan title and offer `basic_7` in renew_tariffs.
            async with http.post(
                f"{ws_url}/api/store/quick-renew-lookup",
                json={"query": f"https://darimiru.xyz/vpnbot/adapt-sub/{sub_uuid}"},
            ) as resp:
                assert resp.status == 200, await resp.text()
                qr = await resp.json()
            assert qr["is_trial"] is False
            assert qr["plan_title"] == "Базовый • 7 дн • 1📱• 7 Гб⚡️"
            assert any(t["key"] == "basic_7" and t["payable_price_rub"] == 45 for t in qr["renew_tariffs"])
            assert any(t["key"] == "basic_30" for t in qr["upgrade_tariffs"])

            # 3) Renew `basic_7` via real order creation + fulfillment -> calls /subs/renew once.
            async with http.post(
                f"{ws_url}/api/store/order",
                json={
                    "tariff_key": "basic_7",
                    "purchase_action": "renew",
                    "target_order_id": "paid_b7_order",
                    "contact": "b7@example.com",
                },
            ) as resp:
                assert resp.status == 200, await resp.text()
                renew_data = await resp.json()
            renewed = await _mark_paid_and_fulfill(factory, renew_data["order_id"])
            assert renewed.status == "delivered"
            assert renewed.purchase_action == "renew"
            assert renewed.access_expires_at is not None and renewed.access_expires_at > orig_exp + timedelta(days=6)
            assert len(adapt.mutating_calls()) == 1
            assert adapt.mutating_calls()[0][0] == "/subs/renew"
            assert adapt.mutating_calls()[0][1]["subscription_uuid"] == sub_uuid

            # 4) Upgrade paid `basic_7` to `basic_30` -> calls /subs/upgrade once.
            async with http.post(
                f"{ws_url}/api/store/order",
                json={
                    "tariff_key": "basic_30",
                    "purchase_action": "upgrade",
                    "target_order_id": "paid_b7_order",
                    "contact": "b7@example.com",
                },
            ) as resp:
                assert resp.status == 200, await resp.text()
                upg_data = await resp.json()
            upgraded = await _mark_paid_and_fulfill(factory, upg_data["order_id"])
            assert upgraded.status == "delivered"
            assert upgraded.purchase_action == "upgrade"
            assert adapt.mutating_calls()[-1][0] == "/subs/upgrade"
            assert adapt.mutating_calls()[-1][1]["subscription_uuid"] == sub_uuid
            assert adapt.mutating_calls()[-1][1]["new_plan_uuid"] == PLAN_BASIC_30
    finally:
        await ws_runner.cleanup()
        await adapt.stop()
        await engine.dispose()


@pytest.mark.asyncio
async def test_sole_unconverted_demo_converts_cleanly_for_both_basic7_and_basic30_e2e(tmp_path, monkeypatch):
    """A genuine first-time demo user preserves their demo key when buying basic_7 (renew) OR basic_30 (upgrade)."""
    from webstore.models import WebOrder

    engine, factory, adapt, ws_runner, ws_url = await _setup_live_env(tmp_path, monkeypatch)
    demo_uuid_1 = "11111111-1111-1111-1111-111111111101"
    demo_uuid_2 = "22222222-2222-2222-2222-222222222202"
    exp_soon = datetime.utcnow() + timedelta(days=2)
    adapt.seed_sub(demo_uuid_1, PLAN_BASIC_7, exp_soon, external_user_id="web_demo_1")
    adapt.seed_sub(demo_uuid_2, PLAN_BASIC_7, exp_soon, external_user_id="web_demo_2")

    async with factory() as s:
        s.add_all(
            [
                WebOrder(
                    order_id="demo_only_1",
                    profile_token="prof_demo_1",
                    tariff_key="demo",
                    tariff_label="Демо-доступ 7 дн.",
                    days=7,
                    amount_rub=0,
                    original_amount_rub=0,
                    contact="demo1@example.com",
                    status="demo",
                    marzban_username=f"adapt_{demo_uuid_1}",
                    subscription_url=f"https://darimiru.xyz/vpnbot/adapt-sub/{demo_uuid_1}",
                    access_expires_at=exp_soon,
                ),
                WebOrder(
                    order_id="demo_only_2",
                    profile_token="prof_demo_2",
                    tariff_key="demo",
                    tariff_label="Демо-доступ 7 дн.",
                    days=7,
                    amount_rub=0,
                    original_amount_rub=0,
                    contact="demo2@example.com",
                    status="demo",
                    marzban_username=f"adapt_{demo_uuid_2}",
                    subscription_url=f"https://darimiru.xyz/vpnbot/adapt-sub/{demo_uuid_2}",
                    access_expires_at=exp_soon,
                ),
            ]
        )
        await s.commit()

    cookies_1 = await _create_auth_cookie(factory, "prof_demo_1")
    cookies_2 = await _create_auth_cookie(factory, "prof_demo_2")
    try:
        # Case A: Sole demo user buys `basic_7` (same plan UUID) -> renews existing demo UUID cleanly!
        async with aiohttp.ClientSession(cookies=cookies_1) as http1:
            async with http1.post(
                f"{ws_url}/api/store/order",
                json={"tariff_key": "basic_7", "purchase_action": "new", "contact": "demo1@example.com"},
            ) as resp:
                assert resp.status == 200, await resp.text()
                d1 = await resp.json()
            o1 = await _mark_paid_and_fulfill(factory, d1["order_id"])
            assert o1.status == "delivered"
            assert o1.purchase_action == "renew"
            assert o1.marzban_username == f"adapt_{demo_uuid_1}"
            assert adapt.mutating_calls()[-1][0] == "/subs/renew"
            assert adapt.mutating_calls()[-1][1]["subscription_uuid"] == demo_uuid_1

        # Case B: Sole demo user buys `basic_30` (different plan UUID) -> upgrades existing demo UUID cleanly!
        async with aiohttp.ClientSession(cookies=cookies_2) as http2:
            async with http2.post(
                f"{ws_url}/api/store/order",
                json={"tariff_key": "basic_30", "purchase_action": "new", "contact": "demo2@example.com"},
            ) as resp:
                assert resp.status == 200, await resp.text()
                d2 = await resp.json()
            o2 = await _mark_paid_and_fulfill(factory, d2["order_id"])
            assert o2.status == "delivered"
            assert o2.purchase_action == "upgrade"
            assert o2.marzban_username == f"adapt_{demo_uuid_2}"
            assert adapt.mutating_calls()[-1][0] == "/subs/upgrade"
            assert adapt.mutating_calls()[-1][1]["subscription_uuid"] == demo_uuid_2
            assert adapt.mutating_calls()[-1][1]["new_plan_uuid"] == PLAN_BASIC_30
    finally:
        await ws_runner.cleanup()
        await adapt.stop()
        await engine.dispose()


@pytest.mark.asyncio
async def test_legacy_direct_new_order_fulfillment_respects_paid_history_and_sole_demo(tmp_path, monkeypatch):
    """Even when a `new` order enters `_fulfill_adapt_order` directly without target_order_id,
    it must NOT hijack returning customers and MUST set a complete baseline for sole-demo users.
    """
    from webstore.models import WebOrder

    engine, factory, adapt, ws_runner, _ws_url = await _setup_live_env(tmp_path, monkeypatch)
    old_uuid = "33333333-3333-3333-3333-333333333303"
    demo_uuid = "44444444-4444-4444-4444-444444444404"
    adapt.seed_sub(old_uuid, PLAN_BASIC_14, datetime.utcnow() - timedelta(hours=1))
    demo_exp = datetime.utcnow() + timedelta(days=3)
    adapt.seed_sub(demo_uuid, PLAN_BASIC_7, demo_exp)

    async with factory() as s:
        s.add_all(
            [
                # Returning profile: old demo + expired paid
                WebOrder(order_id="ret_demo", profile_token="prof_ret", tariff_key="demo", tariff_label="Demo", days=7, amount_rub=0, original_amount_rub=0, contact="r@e.com", status="demo", marzban_username=f"adapt_{old_uuid}", subscription_url=f"https://darimiru.xyz/vpnbot/adapt-sub/{old_uuid}", access_expires_at=datetime.utcnow() - timedelta(days=60)),
                WebOrder(order_id="ret_paid", profile_token="prof_ret", tariff_key="basic_14_17", tariff_label="B14", days=14, amount_rub=90, original_amount_rub=90, contact="r@e.com", status="delivered", marzban_username=f"adapt_{old_uuid}", subscription_url=f"https://darimiru.xyz/vpnbot/adapt-sub/{old_uuid}", access_expires_at=datetime.utcnow() - timedelta(hours=1)),
                WebOrder(order_id="ret_new_direct", profile_token="prof_ret", tariff_key="basic_7", tariff_label="B7", days=7, amount_rub=45, original_amount_rub=45, contact="r@e.com", status="pending", purchase_action="new", target_order_id=None),
                # Pure sole-demo profile
                WebOrder(order_id="pure_demo", profile_token="prof_pure", tariff_key="demo", tariff_label="Demo", days=7, amount_rub=0, original_amount_rub=0, contact="p@e.com", status="demo", marzban_username=f"adapt_{demo_uuid}", subscription_url=f"https://darimiru.xyz/vpnbot/adapt-sub/{demo_uuid}", access_expires_at=demo_exp),
                WebOrder(order_id="pure_new_direct", profile_token="prof_pure", tariff_key="basic_7", tariff_label="B7", days=7, amount_rub=45, original_amount_rub=45, contact="p@e.com", status="pending", purchase_action="new", target_order_id=None),
            ]
        )
        await s.commit()

    try:
        o_ret = await _mark_paid_and_fulfill(factory, "ret_new_direct")
        assert o_ret.status == "delivered"
        assert o_ret.purchase_action == "new"
        assert o_ret.marzban_username != f"adapt_{old_uuid}"
        assert adapt.mutating_calls()[-1][0] == "/subs/create"

        o_pure = await _mark_paid_and_fulfill(factory, "pure_new_direct")
        assert o_pure.status == "delivered"
        assert o_pure.purchase_action == "renew"
        assert o_pure.target_snapshot_expires_at is not None
        assert o_pure.marzban_username == f"adapt_{demo_uuid}"
        assert adapt.mutating_calls()[-1][0] == "/subs/renew"
        assert adapt.mutating_calls()[-1][1]["subscription_uuid"] == demo_uuid
    finally:
        await ws_runner.cleanup()
        await adapt.stop()
        await engine.dispose()


@pytest.mark.asyncio
async def test_free_trial_only_plan_still_rejected_as_renewal(monkeypatch):
    from webstore import routes as ws_routes

    free_trial_uuid = "99999999-9999-9999-9999-999999999999"
    monkeypatch.setattr(ws_routes.settings, "adapt_demo_plan_uuid", free_trial_uuid)
    free_trial = {"days": 3, "price_rub": 0, "adapt_plan_uuid": free_trial_uuid, "adapt_cost_price_usd": 0.03}
    monkeypatch.setattr(ws_routes, "get_adapt_plan_metadata_by_uuid", lambda u: free_trial if u == free_trial_uuid else None)

    with pytest.raises(ValueError, match="платный тариф"):
        ws_routes._effective_adapt_purchase_action("renew", free_trial, free_trial_uuid)

    with pytest.raises(ValueError, match="недоступен"):
        await ws_routes._quote_adapt_purchase(
            None,
            current_plan_uuid=free_trial_uuid,
            current_tariff=free_trial,
            tariff=free_trial,
            expires_at=datetime.utcnow() + timedelta(days=1),
            is_trial=True,
        )
