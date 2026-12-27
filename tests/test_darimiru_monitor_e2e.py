"""Real-IO end-to-end tests for `scripts/darimiru_monitor.py`.

Exercises:
- Real SQLite DBs created from the exact production `WebOrder`, `Payment`, and
  `AdaptWebEventOutbox` schemas, opened strictly read-only (`0o444`, `?mode=ro`).
- Real nginx combined-format log files (`+0300`, locale-independent parsing).
- Real `gost` v2 journal format (`[route]` vs `[http] ... : <error>`).
- Real `openssl`-generated self-signed TLS certificates served over real local
  TLS sockets with SNI + hostname verification + HTTP/1.1 responses.
- Real local Telegram Bot API HTTP server + real authenticated HTTP forward
  proxy (plus direct fallback when proxy is down).
- Deterministic Alertmanager-style state transitions (`OK -> FIRING`, reminder,
  `FIRING -> OK`, retry on Telegram `500`, atomic persistence, `--dry-run`).
- Real CLI subprocess execution from an isolated directory (no `bot/` imports).
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import urllib.request
from typing import Any

import pytest
from sqlalchemy import create_engine

REPO_ROOT = Path(__file__).resolve().parent.parent
MONITOR_SCRIPT = REPO_ROOT / "scripts" / "darimiru_monitor.py"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _make_schema_dbs(root: Path) -> tuple[Path, Path]:
    from bot.models import Base as BotBase
    from webstore.models import Base as WsBase

    bot_db = root / "darimiru_bot.db"
    web_db = root / "webstore.db"
    e_bot = create_engine(f"sqlite:///{bot_db}")
    BotBase.metadata.create_all(e_bot)
    e_bot.dispose()
    e_web = create_engine(f"sqlite:///{web_db}")
    WsBase.metadata.create_all(e_web)
    e_web.dispose()
    return bot_db, web_db


def _start_local_telegram():
    records: list[dict[str, Any]] = []
    mode = {"status": 200}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            payload = json.loads(raw.decode("utf-8"))
            payload["_path"] = self.path
            records.append(payload)
            st = mode["status"]
            body = (
                json.dumps({"ok": True, "result": {"message_id": len(records)}}).encode("utf-8")
                if st == 200
                else json.dumps({"ok": False, "error_code": st}).encode("utf-8")
            )
            self.send_response(st)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            pass

    port = _free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://127.0.0.1:{port}", records, mode


def _start_auth_http_proxy(expected_user: str, expected_pass: str):
    hits = {"count": 0, "fail": False}
    expected_auth = "Basic " + base64.b64encode(f"{expected_user}:{expected_pass}".encode()).decode()

    class ProxyHandler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            hits["count"] += 1
            if hits["fail"]:
                self.send_response(502)
                self.end_headers()
                return
            if self.headers.get("Proxy-Authorization") != expected_auth:
                self.send_response(407)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", "0"))
            data = self.rfile.read(length)
            req = urllib.request.Request(
                self.path,
                data=data,
                headers={"Content-Type": self.headers.get("Content-Type", "application/json")},
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=5) as resp:
                body = resp.read()
                self.send_response(resp.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            pass

    port = _free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), ProxyHandler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, f"http://{expected_user}:{expected_pass}@127.0.0.1:{port}", hits


def _generate_self_signed_cert(tmp_path: Path, cn: str, days: int) -> tuple[Path, Path]:
    cert_path = tmp_path / f"{cn}_{days}.crt"
    key_path = tmp_path / f"{cn}_{days}.key"
    cfg_path = tmp_path / f"{cn}_{days}.cnf"
    cfg_path.write_text(
        f"[req]\n"
        f"distinguished_name=dn\n"
        f"x509_extensions=v3_ext\n"
        f"prompt=no\n"
        f"[dn]\n"
        f"CN={cn}\n"
        f"[v3_ext]\n"
        f"basicConstraints=critical,CA:TRUE\n"
        f"keyUsage=critical,digitalSignature,keyEncipherment,keyCertSign\n"
        f"subjectAltName=DNS:{cn}\n",
        encoding="utf-8",
    )
    subprocess.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-sha256",
            "-nodes",
            "-days",
            str(days),
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-config",
            str(cfg_path),
            "-extensions",
            "v3_ext",
        ],
        check=True,
        capture_output=True,
    )
    return cert_path, key_path


def _start_tls_webstore(cert_path: Path, key_path: Path, *, status: int = 200, body: dict | None = None):
    payload_bytes = json.dumps(body if body is not None else {"authenticated": False}).encode("utf-8")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            if self.path != "/api/store/auth/me":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload_bytes)))
            self.end_headers()
            self.wfile.write(payload_bytes)

        def log_message(self, format, *args):  # noqa: A002
            pass

    port = _free_port()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert_path), keyfile=str(key_path))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, port


def test_sqlite_checks_readonly_and_exact_production_schemas(tmp_path):
    from bot.models import AdaptWebEventOutbox, BalanceTopUp, Payment, PaymentMethod, PaymentStatus, User
    from scripts import darimiru_monitor as mon
    from sqlalchemy.orm import Session
    from webstore.models import WebOrder

    bot_db, web_db = _make_schema_dbs(tmp_path)
    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    now_naive = now.replace(tzinfo=None)

    e_web = create_engine(f"sqlite:///{web_db}")
    with Session(e_web) as s:
        s.add_all(
            [
                WebOrder(order_id="o1", profile_token="p1", tariff_key="b", tariff_label="B", days=30, amount_rub=100, original_amount_rub=100, contact="fresh@example.com", status="paid", paid_at=now_naive - timedelta(minutes=1)),
                WebOrder(order_id="o2", profile_token="p2", tariff_key="b", tariff_label="B", days=30, amount_rub=100, original_amount_rub=100, contact="ok@example.com", status="delivered", paid_at=now_naive - timedelta(hours=2)),
                WebOrder(order_id="o3", profile_token="p3", tariff_key="b", tariff_label="B", days=30, amount_rub=100, original_amount_rub=100, contact="oldfail@example.com", status="failed", paid_at=now_naive - timedelta(hours=30)),
                WebOrder(order_id="o4", profile_token="p4", tariff_key="b", tariff_label="B", days=30, amount_rub=100, original_amount_rub=100, contact="unpaidfail@example.com", status="failed", paid_at=None),
            ]
        )
        s.commit()

    e_bot = create_engine(f"sqlite:///{bot_db}")
    with Session(e_bot) as s:
        user = User(telegram_id=123456, full_name="Test")
        s.add(user)
        s.flush()
        s.add_all(
            [
                # Legacy Oct 2026 paid pending -> must NOT alert (outside 24h window).
                Payment(user_id=user.id, amount=10000, currency="RUB", method=PaymentMethod.YOOKASSA, status=PaymentStatus.PENDING, provider_paid=True, provider_status="succeeded", provider_verified_at=datetime(2026, 10, 20), created_at=datetime(2026, 10, 20)),
                # Unverified recent pending -> must NOT alert.
                Payment(user_id=user.id, amount=10000, currency="RUB", method=PaymentMethod.YOOKASSA, status=PaymentStatus.PENDING, provider_verified_at=None, created_at=now_naive - timedelta(minutes=20)),
                # Regression for payment#380: abandoned unpaid YooKassa checkout polled by bot -> must NOT alert!
                Payment(user_id=user.id, amount=40500, currency="RUB", method=PaymentMethod.YOOKASSA, status=PaymentStatus.PENDING, provider_paid=False, provider_status="pending", provider_verified_at=now_naive - timedelta(minutes=10), created_at=now_naive - timedelta(minutes=15)),
                # Canceled unpaid YooKassa checkout -> must NOT alert!
                Payment(user_id=user.id, amount=40500, currency="RUB", method=PaymentMethod.YOOKASSA, status=PaymentStatus.FAILED, provider_paid=False, provider_status="canceled", provisioning_failure_code="payment_canceled_at_provider", provider_verified_at=now_naive - timedelta(minutes=1), created_at=now_naive - timedelta(minutes=65)),
                # Freshly paid invoice created 20m ago, verified paid 1m ago -> grace period applies, must NOT alert.
                Payment(user_id=user.id, amount=40500, currency="RUB", method=PaymentMethod.YOOKASSA, status=PaymentStatus.PENDING, provider_paid=True, provider_status="succeeded", provider_verified_at=now_naive - timedelta(minutes=1), created_at=now_naive - timedelta(minutes=20)),
                # Completed -> must NOT alert.
                Payment(user_id=user.id, amount=10000, currency="RUB", method=PaymentMethod.YOOKASSA, status=PaymentStatus.COMPLETED, provider_paid=True, provider_status="succeeded", provider_verified_at=now_naive - timedelta(minutes=20), created_at=now_naive - timedelta(minutes=20)),
                # Refunded -> must NOT alert.
                Payment(user_id=user.id, amount=10000, currency="RUB", method=PaymentMethod.YOOKASSA, status=PaymentStatus.REFUNDED, provider_paid=True, provider_status="succeeded", provider_verified_at=now_naive - timedelta(minutes=20), created_at=now_naive - timedelta(minutes=20)),
            ]
        )
        s.add_all(
            [
                # Unpaid abandoned/canceled topups -> must NOT alert.
                BalanceTopUp(user_id=user.id, telegram_id=123456, amount_rub=500.0, provider="yookassa", status="pending", provider_paid=False, provider_status="pending", provider_verified_at=now_naive - timedelta(minutes=10), created_at=now_naive - timedelta(minutes=15)),
                BalanceTopUp(user_id=user.id, telegram_id=123456, amount_rub=500.0, provider="yookassa", status="failed", provider_paid=False, provider_status="canceled", provider_verified_at=now_naive - timedelta(minutes=2), created_at=now_naive - timedelta(minutes=62)),
                # Completed & refunded topups -> must NOT alert.
                BalanceTopUp(user_id=user.id, telegram_id=123456, amount_rub=500.0, provider="yookassa", status="completed", provider_paid=True, provider_status="succeeded", provider_verified_at=now_naive - timedelta(minutes=20), created_at=now_naive - timedelta(minutes=20)),
                BalanceTopUp(user_id=user.id, telegram_id=123456, amount_rub=500.0, provider="yookassa", status="refunded", provider_paid=True, provider_status="succeeded", provider_verified_at=now_naive - timedelta(minutes=20), created_at=now_naive - timedelta(minutes=20)),
            ]
        )
        s.add_all(
            [
                AdaptWebEventOutbox(event_type="subs.created", subscription_uuid="u1", external_user_id="web_1", payload_json="{}", status="sent", attempts=1, next_attempt_at=now_naive, created_at=now_naive),
                AdaptWebEventOutbox(event_type="subs.created", subscription_uuid="u2", external_user_id="web_2", payload_json="{}", status="pending", attempts=2, next_attempt_at=now_naive, created_at=now_naive),
                AdaptWebEventOutbox(event_type="subs.created", subscription_uuid="u3", external_user_id="web_3", payload_json="{}", status="failed", attempts=20, next_attempt_at=now_naive, created_at=now_naive - timedelta(hours=30)),
            ]
        )
        s.commit()

    # Make files read-only (0o444) to prove mode=ro never attempts to open RW.
    os.chmod(web_db, 0o444)
    os.chmod(bot_db, 0o444)
    try:
        assert mon.check_web_stuck_orders(web_db, now=now).ok is True
        assert mon.check_bot_stuck_payments(bot_db, now=now).ok is True
        assert mon.check_adapt_web_outbox(bot_db, now=now).ok is True
    finally:
        os.chmod(web_db, 0o644)
        os.chmod(bot_db, 0o644)

    # Insert genuinely paid unfulfilled rows -> all three must fire with clear Russian details and no PII.
    with Session(e_web) as s:
        s.add_all(
            [
                WebOrder(order_id="o_stuck", profile_token="ps", tariff_key="b", tariff_label="B", days=30, amount_rub=125, original_amount_rub=125, bonus_applied_rub=0, contact="secret@example.com", status="paid", paid_at=now_naive - timedelta(minutes=10)),
                WebOrder(order_id="o_fail", profile_token="pf", tariff_key="b", tariff_label="B", days=30, amount_rub=27, original_amount_rub=45, bonus_applied_rub=18, failure_code="adapt_trial_requires_upgrade", contact="secret2@example.com", status="failed", paid_at=now_naive - timedelta(hours=2)),
            ]
        )
        s.commit()
    with Session(e_bot) as s:
        uid = s.query(User).first().id
        # 1) Provider-paid PENDING > 5m (405 RUB)
        s.add(Payment(user_id=uid, amount=40500, currency="RUB", method=PaymentMethod.YOOKASSA, status=PaymentStatus.PENDING, provider_paid=True, provider_status="succeeded", provider_verified_at=now_naive - timedelta(minutes=10), created_at=now_naive - timedelta(minutes=10)))
        # 2) Provider-paid FAILED after supplier error (359.10 RUB, immediate alert even at 1m)
        s.add(Payment(user_id=uid, amount=35910, currency="RUB", method=PaymentMethod.YOOKASSA, status=PaymentStatus.FAILED, provider_paid=True, provider_status="succeeded", provisioning_failure_code="adapt_api_402", provider_verified_at=now_naive - timedelta(minutes=1), created_at=now_naive - timedelta(minutes=2)))
        # 3) Provider-paid failed BalanceTopUp (500 RUB)
        s.add(BalanceTopUp(user_id=uid, telegram_id=123456, amount_rub=500.0, provider="yookassa", status="failed", provider_paid=True, provider_status="succeeded", provider_failure_code="credit_failed", provider_verified_at=now_naive - timedelta(minutes=1), created_at=now_naive - timedelta(minutes=2)))
        s.add(AdaptWebEventOutbox(event_type="subs.created", subscription_uuid="u4", external_user_id="web_4", payload_json="{}", status="failed", attempts=1, next_attempt_at=now_naive, created_at=now_naive - timedelta(minutes=5)))
        s.add(AdaptWebEventOutbox(event_type="subs.created", subscription_uuid="u5", external_user_id="web_5", payload_json="{}", status="pending", attempts=5, next_attempt_at=now_naive, created_at=now_naive - timedelta(minutes=5)))
        s.commit()

    e_web.dispose()
    e_bot.dispose()

    r_web = mon.check_web_stuck_orders(web_db, now=now)
    assert r_web.ok is False
    assert "Деньги получены на сайте, ключ НЕ выдан" in r_web.summary
    assert "Деньги получены на сайте, ошибка выдачи ключа" in r_web.summary
    assert "web#5 (125 ₽)" in r_web.summary
    assert "web#6 (27 ₽ + 18 ₽ бонус, причина=adapt_trial_requires_upgrade)" in r_web.summary
    assert "secret@example.com" not in r_web.summary
    assert "o_stuck" not in r_web.summary

    r_bot = mon.check_bot_stuck_payments(bot_db, now=now)
    assert r_bot.ok is False
    assert r_bot.details == {"count": 3, "ids": [8, 9], "payment_ids": [8, 9], "topup_ids": [5]}
    assert "Деньги получены в боте, ключ НЕ выдан (2)" in r_bot.summary
    assert "payment#8 (405 ₽, статус=PENDING)" in r_bot.summary
    assert "payment#9 (359.10 ₽, статус=FAILED, причина=adapt_api_402)" in r_bot.summary
    assert "Деньги получены в боте, баланс НЕ зачислен (1)" in r_bot.summary
    assert "topup#5 (500 ₽, статус=failed, причина=credit_failed)" in r_bot.summary

    r_out = mon.check_adapt_web_outbox(bot_db, now=now)
    assert r_out.ok is False
    assert r_out.details["failed_ids"] == [4]
    assert r_out.details["retrying_ids"] == [5]


def test_nginx_adapt_sub_and_gost_parsers(tmp_path):
    from scripts import darimiru_monitor as mon

    now = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    log_path = tmp_path / "access.log"
    uuid = "8c3c5da9-d89a-4d05-90da-57108d6d56c6"

    def line(mins_ago: int, status: int, path: str = f"/vpnbot/adapt-sub/{uuid}") -> str:
        ts = (now - timedelta(minutes=mins_ago)).astimezone(timezone(timedelta(hours=3)))
        months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        stamp = f"{ts.day:02d}/{months[ts.month - 1]}/{ts.year}:{ts.hour:02d}:{ts.minute:02d}:{ts.second:02d} +0300"
        return f'127.0.0.1 - - [{stamp}] "GET {path} HTTP/1.1" {status} 1234 "-" "Happ/6.6"'

    # Below min_samples (5/5 502) -> OK; old entries & /devices ignored.
    log_path.write_text(
        "\n".join(
            [line(2, 502) for _ in range(5)]
            + [line(20, 502) for _ in range(20)]
            + [line(2, 502, f"/vpnbot/adapt-sub/{uuid}/devices") for _ in range(20)]
        ),
        encoding="utf-8",
    )
    assert mon.check_adapt_sub_errors(log_path, now=now).ok is True

    # 6/27 client aborts (499 = 22.2%) with 0 server 5xx -> OK (must not page on single flaky client).
    log_path.write_text(
        "\n".join([line(2, 200) for _ in range(21)] + [line(1, 499) for _ in range(6)]),
        encoding="utf-8",
    )
    r_499_ok = mon.check_adapt_sub_errors(log_path, now=now)
    assert r_499_ok.ok is True
    assert r_499_ok.details["errors_5xx"] == 0 and r_499_ok.details["errors_499"] == 6

    # 9/15 client aborts (499 = 60%) below min_samples_499=20 -> OK.
    log_path.write_text(
        "\n".join([line(2, 200) for _ in range(6)] + [line(1, 499) for _ in range(9)]),
        encoding="utf-8",
    )
    assert mon.check_adapt_sub_errors(log_path, now=now).ok is True

    # 9/20 client aborts (499 = 45% > 40%, >= 20) -> FIRING.
    log_path.write_text(
        "\n".join([line(2, 200) for _ in range(11)] + [line(1, 499) for _ in range(9)]),
        encoding="utf-8",
    )
    r_499_bad = mon.check_adapt_sub_errors(log_path, now=now)
    assert r_499_bad.ok is False and "499" in r_499_bad.summary and r_499_bad.details["errors_5xx"] == 0

    # 2/12 server 502 (16.7% > 15%, >= 10) -> FIRING.
    log_path.write_text(
        "\n".join([line(2, 200) for _ in range(10)] + [line(2, 502), line(1, 502)]),
        encoding="utf-8",
    )
    r_5xx_bad = mon.check_adapt_sub_errors(log_path, now=now)
    assert r_5xx_bad.ok is False and r_5xx_bad.details["total"] == 12 and r_5xx_bad.details["errors_5xx"] == 2
    assert "5xx" in r_5xx_bad.summary

    # 1/12 server 502 (8.3% <= 15%) -> OK.
    log_path.write_text(
        "\n".join([line(2, 200) for _ in range(11)] + [line(1, 502)]),
        encoding="utf-8",
    )
    assert mon.check_adapt_sub_errors(log_path, now=now).ok is True

    # Exact gost v2 format: each request has http.go:161 + http.go:256 [route] + (311/313 or 279).
    def gost_ok() -> str:
        return (
            "Dec 16 11:48:14 host gost[1]: 2026/12/16 11:48:14 http.go:161: [http] u@127.0.0.1:1 -> http://127.0.0.1:3128 -> x:443\n"
            "Dec 16 11:48:14 host gost[1]: 2026/12/16 11:48:14 http.go:256: [route] 127.0.0.1:1 -> http://127.0.0.1:3128 -> 1@ss://1.2.3.4:8443 -> x:443\n"
            "Dec 16 11:48:14 host gost[1]: 2026/12/16 11:48:14 http.go:311: [http] 127.0.0.1:1 <-> x:443\n"
            "Dec 16 11:48:15 host gost[1]: 2026/12/16 11:48:15 http.go:313: [http] 127.0.0.1:1 >-< x:443\n"
        )

    def gost_err() -> str:
        return (
            "Dec 16 11:42:06 host gost[1]: 2026/12/16 11:42:06 http.go:161: [http] u@127.0.0.1:2 -> http://127.0.0.1:3128 -> x:443\n"
            "Dec 16 11:42:06 host gost[1]: 2026/12/16 11:42:06 http.go:256: [route] 127.0.0.1:2 -> http://127.0.0.1:3128 -> 1@ss://1.2.3.4:8443 -> x:443\n"
            "Dec 16 11:42:06 host gost[1]: 2026/12/16 11:42:06 http.go:279: [http] 127.0.0.1:2 -> 127.0.0.1:3128 : dial tcp 1.2.3.4:8443: i/o timeout\n"
        )

    assert mon.check_gost_timeouts(log_text=gost_ok() * 5 + gost_err() * 5).ok is True  # 10 < 20
    assert mon.check_gost_timeouts(log_text=gost_ok() * 23 + gost_err() * 2).ok is True  # 2/25 = 8%
    g_bad = mon.check_gost_timeouts(log_text=gost_ok() * 22 + gost_err() * 3)  # 3/25 = 12%
    assert g_bad.ok is False and g_bad.details["total"] == 25 and g_bad.details["errors"] == 3


@pytest.mark.skipif(shutil.which("openssl") is None, reason="openssl binary required")
def test_https_endpoint_real_tls_certs_and_sni(tmp_path):
    from scripts import darimiru_monitor as mon

    now = datetime.now(timezone.utc)
    cert60, key60 = _generate_self_signed_cert(tmp_path, "darimiru.xyz", 60)
    cert5, key5 = _generate_self_signed_cert(tmp_path, "darimiru.xyz", 5)

    srv60, port60 = _start_tls_webstore(cert60, key60)
    srv5, port5 = _start_tls_webstore(cert5, key5)
    srv_bad, port_bad = _start_tls_webstore(cert60, key60, status=502)
    try:
        r_ok = mon.check_https_endpoints(("darimiru.xyz",), port=port60, now=now, cafile=str(cert60))
        assert r_ok.ok is True
        assert 55 <= r_ok.details["darimiru.xyz"]["cert_days_left"] <= 61

        # Wrong hostname -> hostname verification rejects cert.
        r_sni = mon.check_https_endpoints(("darimiru.ru",), port=port60, now=now, cafile=str(cert60))
        assert r_sni.ok is False

        # Expiring in 5d (< 14d) -> FIRING.
        r_exp = mon.check_https_endpoints(("darimiru.xyz",), port=port5, now=now, cafile=str(cert5))
        assert r_exp.ok is False and "expires in" in r_exp.summary

        # HTTP 502 -> FIRING.
        r_502 = mon.check_https_endpoints(("darimiru.xyz",), port=port_bad, now=now, cafile=str(cert60))
        assert r_502.ok is False and "HTTP 502" in r_502.summary
    finally:
        srv60.shutdown()
        srv5.shutdown()
        srv_bad.shutdown()


def test_services_check_pm2_and_systemd():
    from scripts import darimiru_monitor as mon

    def all_ok(argv, _timeout):
        if argv[0] == "pm2":
            return 0, json.dumps([{"name": "darimiru_bot", "pm2_env": {"status": "online"}}]), ""
        return 0, "active\n", ""

    assert mon.check_services(run_cmd=all_ok).ok is True

    def bot_stopped(argv, _timeout):
        if argv[0] == "pm2":
            return 0, json.dumps([{"name": "darimiru_bot", "pm2_env": {"status": "errored"}}]), ""
        if "psychoproxy" in argv[-1]:
            return 3, "inactive\n", ""
        return 0, "active\n", ""

    r = mon.check_services(run_cmd=bot_stopped)
    assert r.ok is False and "errored" in r.summary and "psychoproxy-tunnel.service=inactive" in r.summary


def test_state_machine_retry_on_telegram_500_and_proxy_fallback(tmp_path):
    from scripts import darimiru_monitor as mon

    tg_srv, tg_base, records, mode = _start_local_telegram()
    proxy_srv, proxy_url, proxy_hits = _start_auth_http_proxy("relayuser", "relaypass")
    state_file = tmp_path / "state.json"
    t0 = datetime(2026, 12, 16, 12, 0, 0, tzinfo=timezone.utc)
    fail_res = [mon.CheckResult("web_stuck_orders", False, "paid>5m=1 (web#99)", {})]
    ok_res = [mon.CheckResult("web_stuck_orders", True, "0 stuck web orders", {})]

    def sender(text: str) -> bool:
        return mon.send_telegram_alert(
            "111:TOKEN_ABCDEFGHIJKLMNOPQRSTUVWX",
            [7001],
            text,
            proxy_url=proxy_url,
            api_base_url=tg_base,
            timeout=5.0,
        )

    try:
        # 1) dry-run does not send or touch state.
        st = mon.load_state(state_file)
        _, ev_dry = mon.run_monitor_cycle(fail_res, st, now=t0, dry_run=True, sender=sender)
        assert ev_dry[0]["kind"] == "firing" and ev_dry[0]["sent"] is False
        assert records == [] and not state_file.exists()

        # 2) Telegram returns 500 -> transition stays unsent (status='ok') so next tick retries.
        mode["status"] = 500
        st, ev1 = mon.run_monitor_cycle(fail_res, st, now=t0, sender=sender)
        mon.save_state_atomic(state_file, st)
        assert ev1[0]["sent"] is False
        assert st["checks"]["web_stuck_orders"]["status"] == "ok"
        assert proxy_hits["count"] >= 1

        # 3) Telegram recovers -> sends FIRING through authenticated proxy.
        mode["status"] = 200
        records.clear()
        st, ev2 = mon.run_monitor_cycle(fail_res, mon.load_state(state_file), now=t0 + timedelta(minutes=5), sender=sender)
        mon.save_state_atomic(state_file, st)
        assert ev2[0]["sent"] is True
        assert st["checks"]["web_stuck_orders"]["status"] == "firing"
        assert len(records) == 1 and int(records[0]["chat_id"]) == 7001

        # 4) Within 60m -> suppressed duplicate.
        st, ev3 = mon.run_monitor_cycle(fail_res, st, now=t0 + timedelta(minutes=15), sender=sender)
        assert ev3 == [] and len(records) == 1

        # 5) After 60m with proxy returning 502 -> falls back to direct and sends reminder.
        proxy_hits["fail"] = True
        st, ev4 = mon.run_monitor_cycle(fail_res, st, now=t0 + timedelta(minutes=70), sender=sender)
        assert ev4[0]["kind"] == "reminder" and ev4[0]["sent"] is True
        assert len(records) == 2

        # 6) Recovery while Telegram 500 -> stays firing; retries on next tick.
        mode["status"] = 500
        st, ev5 = mon.run_monitor_cycle(ok_res, st, now=t0 + timedelta(minutes=75), sender=sender)
        assert ev5[0]["kind"] == "resolved" and ev5[0]["sent"] is False
        assert st["checks"]["web_stuck_orders"]["status"] == "firing"

        mode["status"] = 200
        records.clear()
        st, ev6 = mon.run_monitor_cycle(ok_res, st, now=t0 + timedelta(minutes=80), sender=sender)
        assert ev6[0]["kind"] == "resolved" and ev6[0]["sent"] is True
        assert st["checks"]["web_stuck_orders"]["status"] == "ok"
        assert "Восстановлено" in records[0]["text"]
    finally:
        proxy_srv.shutdown()
        tg_srv.shutdown()


def test_cli_subprocess_isolated_from_repo(tmp_path):
    """Run the script from an empty cwd with copied file to guarantee zero `bot/` imports."""
    from bot.models import Payment, PaymentMethod, PaymentStatus, User
    from sqlalchemy.orm import Session

    root = tmp_path / "app"
    root.mkdir()
    bot_db, web_db = _make_schema_dbs(root)
    nginx_log = tmp_path / "access.log"
    nginx_log.write_text("", encoding="utf-8")
    gost_log = tmp_path / "gost.log"
    gost_log.write_text("", encoding="utf-8")
    state_file = tmp_path / "state" / "monitor.json"

    tg_srv, tg_base, records, _ = _start_local_telegram()
    fake_bot_token = "123:" + ("x" * 24)
    (root / ".env").write_text(
        f"BOT_TOKEN={fake_bot_token}\n"
        f"ADMIN_IDS=111,222,979514796\n"
        f"TECH_ALERT_IDS=111\n"
        f"DATABASE_URL=sqlite+aiosqlite:///./darimiru_bot.db\n",
        encoding="utf-8",
    )
    (root / ".env.webstore").write_text(f"WEBSTORE_DB={web_db}\n", encoding="utf-8")

    isolated_dir = tmp_path / "isolated"
    isolated_dir.mkdir()
    copied_script = isolated_dir / "darimiru_monitor.py"
    shutil.copy2(MONITOR_SCRIPT, copied_script)

    env = {"PATH": os.environ.get("PATH", ""), "TELEGRAM_API_BASE_URL": tg_base}
    common_args = [
        sys.executable,
        str(copied_script),
        "--once",
        "--json",
        "--root",
        str(root),
        "--state-file",
        str(state_file),
        "--nginx-log",
        str(nginx_log),
        "--gost-log",
        str(gost_log),
        "--skip-services",
        "--skip-https",
    ]

    try:
        # Healthy dry-run -> exit 0, ok=true, no state written.
        proc_ok = subprocess.run(common_args + ["--dry-run", "--fail-on-firing"], cwd=str(isolated_dir), env=env, capture_output=True, text=True, check=False)
        assert proc_ok.returncode == 0, proc_ok.stderr
        data_ok = json.loads(proc_ok.stdout)
        assert data_ok["ok"] is True
        assert data_ok["uses_tech_alert_ids"] is True
        assert not state_file.exists()

        # Inject abandoned unpaid payment (like payment#380) -> MUST STAY OK and send 0 alerts!
        now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
        e_bot = create_engine(f"sqlite:///{bot_db}")
        with Session(e_bot) as s:
            u = User(telegram_id=999, full_name="Buyer")
            s.add(u)
            s.flush()
            s.add(
                Payment(
                    user_id=u.id,
                    amount=40500,
                    currency="RUB",
                    method=PaymentMethod.YOOKASSA,
                    status=PaymentStatus.PENDING,
                    provider_paid=False,
                    provider_status="pending",
                    provider_verified_at=now_naive - timedelta(minutes=10),
                    created_at=now_naive - timedelta(minutes=12),
                )
            )
            s.commit()
        proc_unpaid = subprocess.run(common_args + ["--fail-on-firing"], cwd=str(isolated_dir), env=env, capture_output=True, text=True, check=False)
        assert proc_unpaid.returncode == 0, proc_unpaid.stderr
        assert json.loads(proc_unpaid.stdout)["ok"] is True
        assert records == []

        # Inject a genuinely paid unfulfilled bot payment -> live run fires to TECH_ALERT_IDS=111 only.
        with Session(e_bot) as s:
            uid = s.query(User).first().id
            s.add(
                Payment(
                    user_id=uid,
                    amount=40500,
                    currency="RUB",
                    method=PaymentMethod.YOOKASSA,
                    status=PaymentStatus.PENDING,
                    provider_paid=True,
                    provider_status="succeeded",
                    provisioning_failure_code="adapt_api_402",
                    provider_verified_at=now_naive - timedelta(minutes=10),
                    created_at=now_naive - timedelta(minutes=10),
                )
            )
            s.commit()
        e_bot.dispose()

        proc_fail = subprocess.run(common_args + ["--fail-on-firing"], cwd=str(isolated_dir), env=env, capture_output=True, text=True, check=False)
        assert proc_fail.returncode == 1, proc_fail.stderr
        data_fail = json.loads(proc_fail.stdout)
        assert data_fail["ok"] is False
        assert state_file.is_file()
        assert [int(m["chat_id"]) for m in records] == [111]
        assert "payment#2" in records[0]["text"]
        assert "Деньги получены в боте, ключ НЕ выдан" in records[0]["text"]
        assert "405 ₽" in records[0]["text"]
        assert "adapt_api_402" in records[0]["text"]
        assert "payment#1" not in records[0]["text"]
    finally:
        tg_srv.shutdown()


def test_https_connect_proxy_auth_header_and_recipient_fallback():
    from scripts import darimiru_monitor as mon

    # 1) Fallback excludes blocked ID, support-only agents, and SUPPORT_ONLY_NOTIFICATION_IDS.
    assert mon.resolve_recipients({
        "ADMIN_IDS": "2,1,5,979514796",
        "OWNER_IDS": "3",
        "SUPPORT_AGENT_IDS": "4,5",
        "SUPPORT_ONLY_NOTIFICATION_IDS": "5",
    }) == [1, 2, 3]
    assert mon.resolve_recipients({"ADMIN_IDS": "1,2", "TECH_ALERT_IDS": "9,979514796"}) == [9]

    # 2) Verify real HTTPS CONNECT request carries Basic Proxy-Authorization header.
    captured: list[str] = []
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    port = int(srv.getsockname()[1])
    srv.listen(1)

    def _accept_once() -> None:
        conn, _ = srv.accept()
        try:
            captured.append(conn.recv(4096).decode("latin1"))
            conn.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
        finally:
            conn.close()
            srv.close()

    thread = threading.Thread(target=_accept_once, daemon=True)
    thread.start()
    ok = mon._post_telegram_once(
        "https://127.0.0.1:1/bot1:x/sendMessage",
        b"{}",
        proxy_url=f"http://u1:p2@127.0.0.1:{port}",
        timeout=3.0,
    )
    thread.join(3.0)
    assert ok is False
    assert captured
    assert "CONNECT 127.0.0.1:1 HTTP/1.1" in captured[0]
    assert "Proxy-Authorization: Basic dTE6cDI=" in captured[0]
