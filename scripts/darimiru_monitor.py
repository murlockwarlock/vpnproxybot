#!/usr/bin/env python3
"""Standalone, stdlib-only, read-only production health monitor for Darimiru.

Runs independently of `darimiru_bot` and `webstore-darimiru.service` (typically
via systemd timer every 5 minutes) and never imports `bot/` or `webstore/`, so
a broken application release or virtualenv cannot silence monitoring.

All SQLite access uses `?mode=ro` and `PRAGMA query_only=ON`. Alert output
contains only anonymized record IDs and redacted text.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import html
import http.client
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import ssl
import subprocess
import sys
from typing import Any, Callable, Sequence
import urllib.error
import urllib.parse
import urllib.request

_BLOCKED_ADMIN_IDS = frozenset({979514796})
_DEFAULT_DOMAINS = ("darimiru.xyz", "darimiru.ru")
_DEFAULT_NGINX_LOG = "/var/log/nginx/access.log"
_DEFAULT_STATE_FILE = "/var/lib/darimiru-monitor/state.json"
_DEFAULT_REMINDER_SECONDS = 3600.0
_NGINX_TAIL_BYTES = 4 * 1024 * 1024

_ADAPT_SUB_MIN_SAMPLES_5XX = 10
_ADAPT_SUB_MAX_RATE_5XX = 0.15
_ADAPT_SUB_MIN_SAMPLES_499 = 20
_ADAPT_SUB_MAX_RATE_499 = 0.40
_GOST_MIN_SAMPLES = 20
_GOST_MAX_ERROR_RATE = 0.10
_MIN_CERT_DAYS = 14.0
_MSK_TZ = timezone(timedelta(hours=3))

_CHECK_LABELS_RU = {
    "services": "сервисы",
    "web_stuck_orders": "оплаченные невыданные заказы сайта",
    "bot_stuck_payments": "оплаченные невыданные платежи бота",
    "adapt_web_outbox": "очередь вебхуков Adapt",
    "adapt_sub_errors": "обновление подписок Adapt",
    "gost_timeouts": "туннель gost",
    "https_endpoints": "HTTPS и TLS-сертификаты",
}

_MONTHS = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}

_NGINX_ADAPT_RE = re.compile(
    r'\[(\d{2})/([A-Za-z]{3})/(\d{4}):(\d{2}):(\d{2}):(\d{2}) ([+-]\d{2})(\d{2})\] '
    r'"(?:GET|HEAD) /vpnbot/adapt-sub/[0-9a-fA-F-]+(?:\?[^"]*)? HTTP/[^"]+" (\d{3})\b'
)
# Exact gost v2 structural markers verified on production:
#   http.go:256: [route] <src> -> http://<proxy> -> <relay> -> <dst>
#   http.go:279: [http] <src> -> <proxy> : <error>
_GOST_ROUTE_RE = re.compile(r"\[route\]\s+")
_GOST_ERROR_RE = re.compile(r"\[http\]\s+\S+\s+->\s+\S+\s+:\s+.+")

_PROXY_CREDS_RE = re.compile(
    r"(https?|socks[45]h?)://[^:@/\s'\"<>]+:[^@/\s'\"<>]+@", re.IGNORECASE
)
_TELEGRAM_TOKEN_RE = re.compile(r"\bbot\d{6,}:[A-Za-z0-9_-]{20,}\b")
_MIRROR_SUB_RE = re.compile(r"(/vpnbot/(?:adapt|vhq)-sub/)[^\s\"'&<>)\]]+", re.IGNORECASE)
_UPSTREAM_SUB_RE = re.compile(
    r"(https?://(?:network-api\.adaptgroup\.app/sub|sub\.vhq-connect\.online)/)[^\s\"'&<>)\]]+",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


@dataclass(frozen=True)
class CheckResult:
    name: str
    ok: bool
    summary: str
    details: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "summary": self.summary,
            "details": self.details,
        }


def redact_text(value: Any) -> str:
    text = _PROXY_CREDS_RE.sub(r"\1://<redacted>@", str(value))
    text = _TELEGRAM_TOKEN_RE.sub("bot<redacted>", text)
    text = _MIRROR_SUB_RE.sub(r"\1<redacted>", text)
    text = _UPSTREAM_SUB_RE.sub(r"\1<redacted>", text)
    text = _EMAIL_RE.sub("<redacted-email>", text)
    return text


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw_line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def load_env_config(root: Path, env_file: Path | None = None) -> dict[str, str]:
    merged: dict[str, str] = {}
    merged.update(_parse_env_file(root / ".env"))
    merged.update(_parse_env_file(root / ".env.webstore"))
    if env_file is not None:
        merged.update(_parse_env_file(env_file))
    return merged


def _parse_id_list(raw: str) -> list[int]:
    ids: list[int] = []
    for item in raw.split(","):
        clean = item.strip()
        if not clean:
            continue
        try:
            num = int(clean)
        except ValueError:
            continue
        if num in _BLOCKED_ADMIN_IDS or num in ids:
            continue
        ids.append(num)
    return ids


def resolve_recipients(env: dict[str, str]) -> list[int]:
    tech = _parse_id_list(env.get("TECH_ALERT_IDS", ""))
    if tech:
        return sorted(tech)
    excluded = set(_parse_id_list(env.get("SUPPORT_ONLY_NOTIFICATION_IDS", "")))
    admin = set(_parse_id_list(env.get("ADMIN_IDS", "")))
    owner = set(_parse_id_list(env.get("OWNER_IDS", env.get("ADMIN_IDS", ""))))
    return sorted((admin | owner) - excluded)


def resolve_db_paths(root: Path, env: dict[str, str]) -> tuple[Path, Path]:
    raw_bot = env.get("DATABASE_URL", "").strip()
    if raw_bot.startswith("sqlite+aiosqlite:///"):
        bot_rel = raw_bot[len("sqlite+aiosqlite:///") :]
    elif raw_bot.startswith("sqlite:///"):
        bot_rel = raw_bot[len("sqlite:///") :]
    elif raw_bot:
        bot_rel = raw_bot
    else:
        bot_rel = "darimiru_bot.db"
    bot_path = Path(bot_rel)
    if not bot_path.is_absolute():
        bot_path = (root / bot_path).resolve()

    web_rel = env.get("WEBSTORE_DB", "").strip() or "webstore.db"
    web_path = Path(web_rel)
    if not web_path.is_absolute():
        web_path = (root / web_path).resolve()
    return bot_path, web_path


@contextlib.contextmanager
def _open_readonly_sqlite(path: Path):
    if not path.is_file():
        raise FileNotFoundError(f"SQLite file not found: {path.name}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    try:
        conn.execute("PRAGMA query_only=ON")
        yield conn
    finally:
        conn.close()


def _utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _default_run_cmd(argv: Sequence[str], timeout: float = 10.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except FileNotFoundError as exc:
        return 127, "", str(exc)
    except subprocess.TimeoutExpired:
        return 124, "", f"command timed out after {timeout}s"


def check_services(
    *,
    pm2_name: str = "darimiru_bot",
    systemd_units: Sequence[str] = ("webstore-darimiru.service", "psychoproxy-tunnel.service"),
    run_cmd: Callable[[Sequence[str], float], tuple[int, str, str]] = _default_run_cmd,
) -> CheckResult:
    problems: list[str] = []
    states: dict[str, str] = {}

    rc, out, err = run_cmd(["pm2", "jlist"], 10.0)
    if rc != 0:
        states[pm2_name] = f"pm2-error(rc={rc})"
        problems.append(f"pm2 {pm2_name}: {redact_text(err.strip() or f'rc={rc}')}")
    else:
        try:
            procs = json.loads(out)
        except ValueError:
            states[pm2_name] = "pm2-invalid-json"
            problems.append(f"pm2 {pm2_name}: invalid JSON from pm2 jlist")
        else:
            match = next((p for p in procs if isinstance(p, dict) and p.get("name") == pm2_name), None)
            status = str((match or {}).get("pm2_env", {}).get("status", "missing"))
            states[pm2_name] = status
            if status != "online":
                problems.append(f"pm2 {pm2_name}={status}")

    for unit in systemd_units:
        rc, out, err = run_cmd(["systemctl", "is-active", unit], 10.0)
        status = (out.strip().splitlines()[:1] or [f"rc={rc}"])[0]
        states[unit] = status
        if rc != 0 or status != "active":
            detail = status if status else redact_text(err.strip() or f"rc={rc}")
            problems.append(f"{unit}={detail}")

    if problems:
        return CheckResult("services", False, "; ".join(problems), {"states": states})
    return CheckResult("services", True, "all services active", {"states": states})


def _format_kopecks_rub(kopecks: int) -> str:
    if kopecks % 100 == 0:
        return f"{kopecks // 100} ₽"
    return f"{kopecks / 100:.2f} ₽"


def _format_payment_amount(amount: Any, currency: Any, purchase_kopecks: Any, provider_amount_kopecks: Any) -> str:
    cur = str(currency or "RUB").strip().upper()
    if cur == "XTR":
        return f"{int(amount or 0)} ⭐"
    raw_kopecks = provider_amount_kopecks if provider_amount_kopecks is not None else purchase_kopecks
    if raw_kopecks is None:
        raw_kopecks = amount or 0
    return _format_kopecks_rub(int(raw_kopecks))


def _format_topup_amount(amount_rub: Any, amount_kopecks: Any, provider_amount_kopecks: Any) -> str:
    if provider_amount_kopecks is not None:
        return _format_kopecks_rub(int(provider_amount_kopecks))
    if amount_kopecks is not None:
        return _format_kopecks_rub(int(amount_kopecks))
    return _format_kopecks_rub(round(float(amount_rub or 0.0) * 100))


def _format_web_order_item(row: tuple[Any, ...]) -> str:
    oid, amount_rub, original_rub, bonus_rub, failure_code = row
    amt = int(amount_rub or 0)
    orig = int(original_rub or amt)
    bonus = int(bonus_rub or 0)
    if amt > 0 and bonus > 0:
        money = f"{amt} ₽ + {bonus} ₽ бонус"
    elif amt == 0 and bonus > 0:
        money = f"{orig} ₽ (бонус)"
    else:
        money = f"{amt} ₽"
    details = [money]
    if failure_code:
        details.append(f"причина={redact_text(failure_code)}")
    return f"web#{int(oid)} ({', '.join(details)})"


def _format_bot_payment_item(row: tuple[Any, ...]) -> str:
    pid, status, amount, currency, purchase_kopecks, provider_amount_kopecks, failure_code = row
    money = _format_payment_amount(amount, currency, purchase_kopecks, provider_amount_kopecks)
    details = [money, f"статус={str(status or 'UNKNOWN').upper()}"]
    if failure_code:
        details.append(f"причина={redact_text(failure_code)}")
    return f"payment#{int(pid)} ({', '.join(details)})"


def _format_bot_topup_item(row: tuple[Any, ...]) -> str:
    tid, status, amount_rub, amount_kopecks, provider_amount_kopecks, failure_code = row
    money = _format_topup_amount(amount_rub, amount_kopecks, provider_amount_kopecks)
    details = [money, f"статус={str(status or 'unknown').lower()}"]
    if failure_code:
        details.append(f"причина={redact_text(failure_code)}")
    return f"topup#{int(tid)} ({', '.join(details)})"


def check_web_stuck_orders(web_db: Path, *, now: datetime) -> CheckResult:
    cutoff_paid = _utc_iso(now - timedelta(minutes=5))
    cutoff_failed = _utc_iso(now - timedelta(hours=24))
    try:
        with _open_readonly_sqlite(web_db) as conn:
            paid_rows = conn.execute(
                "SELECT id, amount_rub, original_amount_rub, bonus_applied_rub, failure_code "
                "FROM web_orders "
                "WHERE status = 'paid' AND paid_at IS NOT NULL "
                "AND julianday(paid_at) <= julianday(?) "
                "ORDER BY id ASC",
                (cutoff_paid,),
            ).fetchall()
            failed_rows = conn.execute(
                "SELECT id, amount_rub, original_amount_rub, bonus_applied_rub, failure_code "
                "FROM web_orders "
                "WHERE status = 'failed' AND paid_at IS NOT NULL "
                "AND julianday(paid_at) >= julianday(?) "
                "ORDER BY id ASC",
                (cutoff_failed,),
            ).fetchall()
    except Exception as exc:
        return CheckResult("web_stuck_orders", False, f"DB read error: {redact_text(exc)}", {})

    paid_ids = [int(r[0]) for r in paid_rows]
    failed_ids = [int(r[0]) for r in failed_rows]
    parts: list[str] = []
    if paid_rows:
        sample = ", ".join(_format_web_order_item(r) for r in paid_rows[:10])
        parts.append(f"Деньги получены на сайте, ключ НЕ выдан (>5 мин, {len(paid_rows)}): {sample}")
    if failed_rows:
        sample = ", ".join(_format_web_order_item(r) for r in failed_rows[:10])
        parts.append(f"Деньги получены на сайте, ошибка выдачи ключа ({len(failed_rows)}): {sample}")
    ok = not paid_rows and not failed_rows
    summary = "0 оплаченных невыданных заказов сайта" if ok else "\n".join(parts)
    return CheckResult(
        "web_stuck_orders",
        ok,
        summary,
        {
            "paid_stuck_ids": paid_ids[:20],
            "paid_stuck_count": len(paid_ids),
            "failed_recent_ids": failed_ids[:20],
            "failed_recent_count": len(failed_ids),
        },
    )


def check_bot_stuck_payments(bot_db: Path, *, now: datetime) -> CheckResult:
    window_start = _utc_iso(now - timedelta(hours=24))
    grace_cutoff = _utc_iso(now - timedelta(minutes=5))
    try:
        with _open_readonly_sqlite(bot_db) as conn:
            payment_rows = conn.execute(
                "SELECT id, status, amount, currency, purchase_kopecks, "
                "provider_amount_kopecks, provisioning_failure_code "
                "FROM payments "
                "WHERE (COALESCE(provider_paid, 0) = 1 OR LOWER(COALESCE(provider_status, '')) = 'succeeded') "
                "AND UPPER(COALESCE(status, '')) NOT IN ('COMPLETED', 'REFUNDED') "
                "AND julianday(COALESCE(provider_verified_at, created_at)) >= julianday(?) "
                "AND ("
                "  UPPER(COALESCE(status, '')) = 'FAILED' "
                "  OR julianday(COALESCE(provider_verified_at, created_at)) <= julianday(?)"
                ") "
                "ORDER BY id ASC",
                (window_start, grace_cutoff),
            ).fetchall()

            topup_rows: list[tuple[Any, ...]] = []
            has_topups = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='balance_topups'"
            ).fetchone()
            if has_topups:
                topup_rows = conn.execute(
                    "SELECT id, status, amount_rub, amount_kopecks, "
                    "provider_amount_kopecks, provider_failure_code "
                    "FROM balance_topups "
                    "WHERE (COALESCE(provider_paid, 0) = 1 OR LOWER(COALESCE(provider_status, '')) = 'succeeded') "
                    "AND UPPER(COALESCE(status, '')) NOT IN ('COMPLETED', 'REFUNDED') "
                    "AND julianday(COALESCE(provider_verified_at, created_at)) >= julianday(?) "
                    "AND ("
                    "  UPPER(COALESCE(status, '')) = 'FAILED' "
                    "  OR julianday(COALESCE(provider_verified_at, created_at)) <= julianday(?)"
                    ") "
                    "ORDER BY id ASC",
                    (window_start, grace_cutoff),
                ).fetchall()
    except Exception as exc:
        return CheckResult("bot_stuck_payments", False, f"DB read error: {redact_text(exc)}", {})

    payment_ids = [int(r[0]) for r in payment_rows]
    topup_ids = [int(r[0]) for r in topup_rows]
    parts: list[str] = []
    if payment_rows:
        sample = ", ".join(_format_bot_payment_item(r) for r in payment_rows[:10])
        parts.append(f"Деньги получены в боте, ключ НЕ выдан ({len(payment_rows)}): {sample}")
    if topup_rows:
        sample = ", ".join(_format_bot_topup_item(r) for r in topup_rows[:10])
        parts.append(f"Деньги получены в боте, баланс НЕ зачислен ({len(topup_rows)}): {sample}")

    ok = not payment_rows and not topup_rows
    summary = "0 оплаченных невыданных платежей бота" if ok else "\n".join(parts)
    return CheckResult(
        "bot_stuck_payments",
        ok,
        summary,
        {
            "count": len(payment_ids) + len(topup_ids),
            "ids": payment_ids[:20],
            "payment_ids": payment_ids[:20],
            "topup_ids": topup_ids[:20],
        },
    )


def check_adapt_web_outbox(bot_db: Path, *, now: datetime) -> CheckResult:
    window_start = _utc_iso(now - timedelta(hours=24))
    try:
        with _open_readonly_sqlite(bot_db) as conn:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='adapt_web_event_outbox'"
            ).fetchone()
            if not exists:
                return CheckResult("adapt_web_outbox", True, "table not initialized yet", {"present": False})
            failed_rows = [
                int(r[0])
                for r in conn.execute(
                    "SELECT id FROM adapt_web_event_outbox "
                    "WHERE status = 'failed' AND julianday(created_at) >= julianday(?) "
                    "ORDER BY id ASC",
                    (window_start,),
                ).fetchall()
            ]
            retrying_rows = [
                int(r[0])
                for r in conn.execute(
                    "SELECT id FROM adapt_web_event_outbox "
                    "WHERE status = 'pending' AND attempts >= 5 "
                    "ORDER BY id ASC"
                ).fetchall()
            ]
    except Exception as exc:
        return CheckResult("adapt_web_outbox", False, f"DB read error: {redact_text(exc)}", {})

    parts: list[str] = []
    if failed_rows:
        parts.append(f"failed<24h={len(failed_rows)} ({', '.join(f'outbox#{i}' for i in failed_rows[:10])})")
    if retrying_rows:
        parts.append(f"pending>=5={len(retrying_rows)} ({', '.join(f'outbox#{i}' for i in retrying_rows[:10])})")
    ok = not failed_rows and not retrying_rows
    summary = "0 stuck outbox events" if ok else "; ".join(parts)
    return CheckResult(
        "adapt_web_outbox",
        ok,
        summary,
        {"present": True, "failed_count": len(failed_rows), "failed_ids": failed_rows[:20], "retrying_count": len(retrying_rows), "retrying_ids": retrying_rows[:20]},
    )


def _read_tail_text(path: Path, max_bytes: int = _NGINX_TAIL_BYTES) -> str:
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            fh.readline()  # discard partial first line
        return fh.read().decode("utf-8", errors="replace")


def check_adapt_sub_errors(
    nginx_log: Path,
    *,
    now: datetime,
    window_minutes: int = 15,
    min_samples_5xx: int = _ADAPT_SUB_MIN_SAMPLES_5XX,
    max_rate_5xx: float = _ADAPT_SUB_MAX_RATE_5XX,
    min_samples_499: int = _ADAPT_SUB_MIN_SAMPLES_499,
    max_rate_499: float = _ADAPT_SUB_MAX_RATE_499,
) -> CheckResult:
    if not nginx_log.is_file():
        return CheckResult("adapt_sub_errors", False, f"нет лога nginx: {nginx_log.name}", {})
    cutoff = now.astimezone(timezone.utc) - timedelta(minutes=window_minutes)
    total = 0
    errors_5xx = 0
    errors_499 = 0
    try:
        text = _read_tail_text(nginx_log)
    except Exception as exc:
        return CheckResult("adapt_sub_errors", False, f"ошибка чтения лога nginx: {redact_text(exc)}", {})

    for line in text.splitlines():
        if "/vpnbot/adapt-sub/" not in line:
            continue
        match = _NGINX_ADAPT_RE.search(line)
        if not match:
            continue
        day, mon_s, year, hour, minute, second, tz_h, tz_m, status_s = match.groups()
        month = _MONTHS.get(mon_s)
        if month is None:
            continue
        tz_hours = int(tz_h)
        tz_mins = int(tz_m) * (-1 if tz_h.startswith("-") else 1)
        tz = timezone(timedelta(hours=tz_hours, minutes=tz_mins))
        ts = datetime(int(year), month, int(day), int(hour), int(minute), int(second), tzinfo=tz)
        if ts.astimezone(timezone.utc) < cutoff:
            continue
        total += 1
        status = int(status_s)
        if status >= 500:
            errors_5xx += 1
        elif status == 499:
            errors_499 += 1

    rate_5xx = (errors_5xx / total) if total > 0 else 0.0
    rate_499 = (errors_499 / total) if total > 0 else 0.0
    details = {
        "total": total,
        "errors_5xx": errors_5xx,
        "errors_499": errors_499,
        "rate_5xx": round(rate_5xx, 4),
        "rate_499": round(rate_499, 4),
    }

    breaches: list[str] = []
    if total >= min_samples_5xx and rate_5xx > max_rate_5xx:
        breaches.append(
            f"серверные 5xx: {errors_5xx}/{total} ({rate_5xx * 100:.1f}%, лимит {max_rate_5xx * 100:.0f}%)"
        )
    if total >= min_samples_499 and rate_499 > max_rate_499:
        breaches.append(
            f"массовые обрывы клиентов (499): {errors_499}/{total} ({rate_499 * 100:.1f}%, лимит {max_rate_499 * 100:.0f}%)"
        )

    if breaches:
        summary = f"за {window_minutes} мин — " + "; ".join(breaches)
        if not any("5xx" in b for b in breaches):
            summary += f"; 5xx: {errors_5xx}/{total}"
        if not any("499" in b for b in breaches):
            summary += f"; обрывы клиентов (499): {errors_499}/{total}"
        return CheckResult("adapt_sub_errors", False, summary, details)

    if total < min_samples_5xx:
        return CheckResult(
            "adapt_sub_errors",
            True,
            f"за {window_minutes} мин: 5xx {errors_5xx}/{total}, обрывы клиентов (499) {errors_499}/{total} "
            f"(мало запросов, минимум {min_samples_5xx})",
            details,
        )
    return CheckResult(
        "adapt_sub_errors",
        True,
        f"за {window_minutes} мин: 5xx {errors_5xx}/{total} ({rate_5xx * 100:.1f}%), "
        f"обрывы клиентов (499) {errors_499}/{total} ({rate_499 * 100:.1f}%)",
        details,
    )


def parse_gost_journal_counts(text: str) -> tuple[int, int]:
    total = 0
    errors = 0
    for line in text.splitlines():
        if _GOST_ROUTE_RE.search(line):
            total += 1
        elif _GOST_ERROR_RE.search(line):
            errors += 1
    return total, errors


def check_gost_timeouts(
    *,
    unit: str = "psychoproxy-tunnel.service",
    window_minutes: int = 60,
    min_samples: int = _GOST_MIN_SAMPLES,
    max_error_rate: float = _GOST_MAX_ERROR_RATE,
    log_text: str | None = None,
    run_cmd: Callable[[Sequence[str], float], tuple[int, str, str]] = _default_run_cmd,
) -> CheckResult:
    if log_text is None:
        rc, out, err = run_cmd(
            ["journalctl", "-u", unit, "--since", f"{window_minutes} min ago", "--no-pager"],
            15.0,
        )
        if rc != 0:
            return CheckResult(
                "gost_timeouts",
                False,
                f"journalctl error (rc={rc}): {redact_text(err.strip())}",
                {},
            )
        text = out
    else:
        text = log_text

    total, errors = parse_gost_journal_counts(text)
    rate = (errors / total) if total > 0 else 0.0
    if total < min_samples:
        return CheckResult(
            "gost_timeouts",
            True,
            f"{errors}/{total} tunnel errors in {window_minutes}m (below min_samples={min_samples})",
            {"total": total, "errors": errors, "rate": round(rate, 4)},
        )
    ok = rate <= max_error_rate
    return CheckResult(
        "gost_timeouts",
        ok,
        f"{errors}/{total} ({rate * 100:.1f}%) tunnel errors in {window_minutes}m (limit {max_error_rate * 100:.0f}%)",
        {"total": total, "errors": errors, "rate": round(rate, 4)},
    )


def probe_https_endpoint(
    domain: str,
    *,
    connect_host: str = "127.0.0.1",
    port: int = 443,
    path: str = "/api/store/auth/me",
    timeout: float = 8.0,
    now: datetime,
    min_cert_days: float = _MIN_CERT_DAYS,
    cafile: str | None = None,
) -> tuple[bool, str, dict[str, Any]]:
    ctx = ssl.create_default_context(cafile=cafile)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    try:
        with socket.create_connection((connect_host, port), timeout=timeout) as raw_sock:
            with ctx.wrap_socket(raw_sock, server_hostname=domain) as tls_sock:
                cert = tls_sock.getpeercert()
                not_after = cert.get("notAfter") if isinstance(cert, dict) else None
                if not not_after:
                    return False, f"{domain}: certificate missing notAfter", {}
                not_after_ts = ssl.cert_time_to_seconds(not_after)
                days_left = (not_after_ts - now.astimezone(timezone.utc).timestamp()) / 86400.0

                req = (
                    f"GET {path} HTTP/1.1\r\n"
                    f"Host: {domain}\r\n"
                    f"User-Agent: darimiru-monitor/1.0\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii")
                tls_sock.sendall(req)
                resp = http.client.HTTPResponse(tls_sock)
                resp.begin()
                body = resp.read(65536)
                status = int(resp.status)
    except Exception as exc:
        return False, f"{domain}: {type(exc).__name__}: {redact_text(exc)}", {}

    info = {"status": status, "cert_days_left": round(days_left, 1)}
    if status != 200:
        return False, f"{domain}: HTTP {status}", info
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return False, f"{domain}: invalid JSON", info
    if not isinstance(payload, dict) or payload.get("authenticated") is not False:
        return False, f"{domain}: unexpected auth/me payload", info
    if days_left < min_cert_days:
        return False, f"{domain}: TLS cert expires in {days_left:.1f}d (<{min_cert_days:.0f}d)", info
    return True, f"{domain}: HTTP 200, cert {days_left:.0f}d", info


def check_https_endpoints(
    domains: Sequence[str] = _DEFAULT_DOMAINS,
    *,
    connect_host: str = "127.0.0.1",
    port: int = 443,
    path: str = "/api/store/auth/me",
    now: datetime,
    min_cert_days: float = _MIN_CERT_DAYS,
    cafile: str | None = None,
) -> CheckResult:
    problems: list[str] = []
    ok_parts: list[str] = []
    details: dict[str, Any] = {}
    for domain in domains:
        ok, msg, info = probe_https_endpoint(
            domain,
            connect_host=connect_host,
            port=port,
            path=path,
            now=now,
            min_cert_days=min_cert_days,
            cafile=cafile,
        )
        details[domain] = info
        if ok:
            ok_parts.append(msg)
        else:
            problems.append(msg)
    if problems:
        return CheckResult("https_endpoints", False, "; ".join(problems), details)
    return CheckResult("https_endpoints", True, "; ".join(ok_parts), details)


def _post_telegram_once(
    url: str,
    payload_bytes: bytes,
    *,
    proxy_url: str | None = None,
    timeout: float = 15.0,
) -> bool:
    handlers: list[urllib.request.BaseHandler] = []
    headers = {"Content-Type": "application/json"}
    if proxy_url:
        parsed = urllib.parse.urlsplit(proxy_url)
        scheme = parsed.scheme.lower()
        if scheme not in ("http", "https"):
            return False
        handlers.append(urllib.request.ProxyHandler({"http": proxy_url, "https": proxy_url}))
        if parsed.username is not None and url.lower().startswith("http://"):
            creds = f"{urllib.parse.unquote(parsed.username)}:{urllib.parse.unquote(parsed.password or '')}"
            token = base64.b64encode(creds.encode("utf-8")).decode("ascii")
            headers["Proxy-Authorization"] = f"Basic {token}"
    else:
        handlers.append(urllib.request.ProxyHandler({}))

    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, data=payload_bytes, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read(16384).decode("utf-8", errors="replace"))
            return isinstance(data, dict) and data.get("ok") is True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def send_telegram_alert(
    bot_token: str,
    recipient_ids: Sequence[int],
    text: str,
    *,
    proxy_url: str = "",
    api_base_url: str | None = None,
    timeout: float = 15.0,
) -> bool:
    recipients = sorted({int(i) for i in recipient_ids if i})
    if not bot_token or not recipients:
        return False
    base = (api_base_url or os.getenv("TELEGRAM_API_BASE_URL") or "https://api.telegram.org").strip().rstrip("/")
    url = f"{base}/bot{bot_token}/sendMessage"
    delivered = 0
    clean_proxy = proxy_url.strip()
    for chat_id in recipients:
        body = json.dumps(
            {
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
            ensure_ascii=False,
        ).encode("utf-8")
        ok = False
        if clean_proxy:
            ok = _post_telegram_once(url, body, proxy_url=clean_proxy, timeout=timeout)
        if not ok:
            ok = _post_telegram_once(url, body, proxy_url=None, timeout=timeout)
        if ok:
            delivered += 1
    return delivered > 0


def load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"checks": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("checks"), dict):
            return data
    except (OSError, ValueError):
        pass
    return {"checks": {}}


def save_state_atomic(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _format_alert(kind: str, result: CheckResult, now: datetime) -> str:
    label = _CHECK_LABELS_RU.get(result.name, result.name)
    safe_label = html.escape(label)
    safe_summary = html.escape(redact_text(result.summary))
    ts_msk = now.astimezone(_MSK_TZ).strftime("%Y-%m-%d %H:%M:%S МСК")
    ts_utc = now.astimezone(timezone.utc).strftime("%H:%M:%S UTC")
    if kind == "firing":
        header = f"🚨 <b>Монитор Darimiru: {safe_label}</b>"
    elif kind == "reminder":
        header = f"⏰ <b>Монитор Darimiru: сохраняется сбой ({safe_label})</b>"
    else:
        header = f"✅ <b>Восстановлено: {safe_label}</b>"
    return f"{header}\n\n{safe_summary}\nВремя: <code>{ts_msk} ({ts_utc})</code>"


def run_monitor_cycle(
    results: Sequence[CheckResult],
    state: dict[str, Any],
    *,
    now: datetime,
    reminder_seconds: float = _DEFAULT_REMINDER_SECONDS,
    dry_run: bool = False,
    sender: Callable[[str], bool] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Evaluate state transitions and dispatch alerts, retrying failed sends on the next tick."""
    now_ts = now.astimezone(timezone.utc).timestamp()
    prev_checks = state.get("checks") if isinstance(state.get("checks"), dict) else {}
    new_checks: dict[str, Any] = dict(prev_checks)
    events: list[dict[str, Any]] = []

    def _emit(kind: str, result: CheckResult) -> bool:
        message = _format_alert(kind, result, now)
        sent = False
        if not dry_run and sender is not None:
            sent = bool(sender(message))
        events.append({"check": result.name, "kind": kind, "sent": sent, "dry_run": dry_run, "summary": result.summary})
        return sent

    for result in results:
        prev = prev_checks.get(result.name)
        if not isinstance(prev, dict):
            prev = {"status": "ok", "since": None, "last_notified_at": None}
        prev_status = str(prev.get("status") or "ok")

        if not result.ok:
            since = prev.get("since") if prev.get("since") is not None else now_ts
            if prev_status != "firing":
                sent = _emit("firing", result)
                if sent:
                    new_checks[result.name] = {
                        "status": "firing",
                        "since": since,
                        "last_notified_at": now_ts,
                        "last_summary": result.summary,
                    }
                else:
                    # Keep status='ok' so the next run retries the unsent FIRING transition.
                    new_checks[result.name] = {
                        "status": "ok",
                        "since": since,
                        "last_notified_at": None,
                        "last_summary": result.summary,
                    }
            else:
                last_notif = prev.get("last_notified_at")
                due = last_notif is None or (now_ts - float(last_notif)) >= reminder_seconds
                if due:
                    sent = _emit("reminder", result)
                    new_checks[result.name] = {
                        "status": "firing",
                        "since": since,
                        "last_notified_at": now_ts if sent else last_notif,
                        "last_summary": result.summary,
                    }
                else:
                    new_checks[result.name] = {
                        "status": "firing",
                        "since": since,
                        "last_notified_at": last_notif,
                        "last_summary": result.summary,
                    }
        else:
            if prev_status == "firing":
                sent = _emit("resolved", result)
                if sent:
                    new_checks[result.name] = {
                        "status": "ok",
                        "since": None,
                        "last_notified_at": None,
                        "last_summary": result.summary,
                    }
                else:
                    # Keep status='firing' so the next run retries the unsent recovery notice.
                    new_checks[result.name] = dict(prev)
            else:
                new_checks[result.name] = {
                    "status": "ok",
                    "since": None,
                    "last_notified_at": None,
                    "last_summary": result.summary,
                }

    return {"checks": new_checks, "updated_at": _utc_iso(now)}, events


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Darimiru standalone read-only production monitor")
    parser.add_argument("--once", action="store_true", help="Run a single monitoring cycle (default)")
    parser.add_argument("--dry-run", action="store_true", help="Do not send Telegram alerts or write state")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print structured JSON report")
    parser.add_argument("--fail-on-firing", action="store_true", help="Exit 1 when any check fails")
    parser.add_argument("--root", default="/root/telegram_bots/darimiru_bot", help="Application root directory")
    parser.add_argument("--env-file", default="", help="Optional extra env file (overrides root .env)")
    parser.add_argument("--state-file", default=_DEFAULT_STATE_FILE, help="Persistent JSON state path")
    parser.add_argument("--nginx-log", default=_DEFAULT_NGINX_LOG, help="Nginx access log path")
    parser.add_argument("--gost-log", default="", help="Optional file with gost log output instead of journalctl")
    parser.add_argument("--domains", default=",".join(_DEFAULT_DOMAINS), help="Comma-separated HTTPS domains")
    parser.add_argument("--https-host", default="127.0.0.1", help="Target host IP for HTTPS SNI probes")
    parser.add_argument("--https-port", type=int, default=443, help="Target port for HTTPS SNI probes")
    parser.add_argument("--cafile", default="", help="Optional CA bundle for HTTPS SNI probes")
    parser.add_argument("--skip-services", action="store_true", help="Skip pm2/systemctl checks")
    parser.add_argument("--skip-https", action="store_true", help="Skip HTTPS/TLS endpoint checks")
    parser.add_argument("--reminder-seconds", type=float, default=_DEFAULT_REMINDER_SECONDS)
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    env = load_env_config(root, Path(args.env_file) if args.env_file else None)
    bot_db, web_db = resolve_db_paths(root, env)
    now = datetime.now(timezone.utc)

    results: list[CheckResult] = []
    if not args.skip_services:
        results.append(check_services())
    results.append(check_web_stuck_orders(web_db, now=now))
    results.append(check_bot_stuck_payments(bot_db, now=now))
    results.append(check_adapt_web_outbox(bot_db, now=now))
    results.append(check_adapt_sub_errors(Path(args.nginx_log), now=now))
    gost_text = Path(args.gost_log).read_text(encoding="utf-8", errors="replace") if args.gost_log else None
    results.append(check_gost_timeouts(log_text=gost_text))
    if not args.skip_https:
        domains = tuple(d.strip() for d in args.domains.split(",") if d.strip())
        results.append(
            check_https_endpoints(
                domains,
                connect_host=args.https_host,
                port=args.https_port,
                now=now,
                cafile=args.cafile or None,
            )
        )

    state_path = Path(args.state_file)
    state = load_state(state_path)
    bot_token = env.get("ADMIN_BOT_TOKEN", "").strip() or env.get("BOT_TOKEN", "").strip()
    recipients = resolve_recipients(env)
    proxy_url = env.get("TELEGRAM_PROXY", "").strip()
    api_base = os.getenv("TELEGRAM_API_BASE_URL") or None

    def _sender(text: str) -> bool:
        return send_telegram_alert(
            bot_token,
            recipients,
            text,
            proxy_url=proxy_url,
            api_base_url=api_base,
        )

    new_state, events = run_monitor_cycle(
        results,
        state,
        now=now,
        reminder_seconds=args.reminder_seconds,
        dry_run=args.dry_run,
        sender=_sender,
    )
    if not args.dry_run:
        save_state_atomic(state_path, new_state)

    overall_ok = all(r.ok for r in results)
    report = {
        "ok": overall_ok,
        "checked_at": _utc_iso(now),
        "dry_run": args.dry_run,
        "recipient_count": len(recipients),
        "uses_tech_alert_ids": bool(_parse_id_list(env.get("TECH_ALERT_IDS", ""))),
        "checks": [r.to_dict() for r in results],
        "events": events,
    }
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        for r in results:
            mark = "OK" if r.ok else "FAIL"
            print(f"[{mark}] {r.name}: {r.summary}")

    if args.fail_on_firing and not overall_ok:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
