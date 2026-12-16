"""Durable lease-based outbox forwarding verified Adapt `web_*` events to webstore."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import json
import logging
from typing import Any
from uuid import uuid4

import aiohttp
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError

from bot import database as database_module
from bot.config import settings
from bot.database import async_session
from bot.models import AdaptWebEventOutbox
from bot.services.alert_routing import redact_sensitive_text
from bot.services.notifications import notify_admins_issue

logger = logging.getLogger(__name__)

_LEASE_DURATION = timedelta(minutes=2)
_RETRY_DELAYS_SECONDS = (5, 15, 60, 300, 900, 1800, 3600)
MAX_ATTEMPTS = 20
_PERMANENT_HTTP_STATUSES = frozenset({400, 403, 404})
_BRIDGE_TIMEOUT = aiohttp.ClientTimeout(total=15)
_DEFAULT_ASYNC_SESSION = async_session


def _session_factory(session_factory=None):
    if session_factory is not None:
        return session_factory
    if async_session is not _DEFAULT_ASYNC_SESSION:
        return async_session
    return database_module.async_session


def _retry_delay_for_attempt(attempt: int) -> timedelta:
    idx = min(max(int(attempt) - 1, 0), len(_RETRY_DELAYS_SECONDS) - 1)
    return timedelta(seconds=_RETRY_DELAYS_SECONDS[idx])


def _due_clause(now: datetime):
    return or_(
        and_(
            AdaptWebEventOutbox.status == "pending",
            AdaptWebEventOutbox.next_attempt_at <= now,
        ),
        and_(
            AdaptWebEventOutbox.status == "sending",
            or_(
                AdaptWebEventOutbox.lease_expires_at.is_(None),
                AdaptWebEventOutbox.lease_expires_at <= now,
            ),
        ),
    )


async def enqueue_adapt_web_event(
    session,
    *,
    event_type: str,
    subscription_uuid: str,
    external_user_id: str,
    event_data: dict[str, Any],
    now: datetime | None = None,
) -> AdaptWebEventOutbox:
    """Persist an Adapt webhook event idempotently by `(event_type, subscription_uuid, external_user_id)`."""
    clean_event = str(event_type).strip()
    clean_uuid = str(subscription_uuid).strip()
    clean_ext = str(external_user_id).strip()
    ts = now or datetime.utcnow()

    existing = await session.scalar(
        select(AdaptWebEventOutbox)
        .where(AdaptWebEventOutbox.event_type == clean_event)
        .where(AdaptWebEventOutbox.subscription_uuid == clean_uuid)
        .where(AdaptWebEventOutbox.external_user_id == clean_ext)
        .limit(1)
    )
    if existing is not None:
        return existing

    row = AdaptWebEventOutbox(
        event_type=clean_event,
        subscription_uuid=clean_uuid,
        external_user_id=clean_ext,
        payload_json=json.dumps(dict(event_data), ensure_ascii=False),
        status="pending",
        attempts=0,
        next_attempt_at=ts,
        created_at=ts,
    )
    try:
        async with session.begin_nested():
            session.add(row)
            await session.flush()
    except IntegrityError:
        existing = await session.scalar(
            select(AdaptWebEventOutbox)
            .where(AdaptWebEventOutbox.event_type == clean_event)
            .where(AdaptWebEventOutbox.subscription_uuid == clean_uuid)
            .where(AdaptWebEventOutbox.external_user_id == clean_ext)
            .limit(1)
        )
        if existing is None:
            raise
        return existing
    return row


async def _claim_due_event(
    factory,
    *,
    now: datetime,
    event_id: int | None = None,
) -> tuple[int, str] | None:
    async with factory() as session:
        conditions = [_due_clause(now)]
        if event_id is not None:
            conditions.append(AdaptWebEventOutbox.id == int(event_id))
        row_id = await session.scalar(
            select(AdaptWebEventOutbox.id)
            .where(and_(*conditions))
            .order_by(
                AdaptWebEventOutbox.next_attempt_at.asc(),
                AdaptWebEventOutbox.created_at.asc(),
                AdaptWebEventOutbox.id.asc(),
            )
            .limit(1)
        )
        if row_id is None:
            return None

        token = uuid4().hex
        result = await session.execute(
            update(AdaptWebEventOutbox)
            .where(AdaptWebEventOutbox.id == row_id)
            .where(_due_clause(now))
            .values(
                status="sending",
                attempts=AdaptWebEventOutbox.attempts + 1,
                lease_token=token,
                lease_expires_at=now + _LEASE_DURATION,
                last_attempt_at=now,
            )
        )
        if int(result.rowcount or 0) != 1:
            await session.rollback()
            return None
        await session.commit()
        return int(row_id), token


async def _mark_sent(factory, *, row_id: int, lease_token: str, now: datetime) -> bool:
    async with factory() as session:
        result = await session.execute(
            update(AdaptWebEventOutbox)
            .where(AdaptWebEventOutbox.id == row_id)
            .where(AdaptWebEventOutbox.status == "sending")
            .where(AdaptWebEventOutbox.lease_token == lease_token)
            .values(
                status="sent",
                sent_at=now,
                lease_token=None,
                lease_expires_at=None,
                last_error=None,
            )
        )
        await session.commit()
        return int(result.rowcount or 0) == 1


async def _mark_failed(
    factory,
    *,
    row_id: int,
    lease_token: str,
    error_text: str,
) -> bool:
    safe_error = redact_sensitive_text(error_text)[:1000]
    async with factory() as session:
        result = await session.execute(
            update(AdaptWebEventOutbox)
            .where(AdaptWebEventOutbox.id == row_id)
            .where(AdaptWebEventOutbox.status == "sending")
            .where(AdaptWebEventOutbox.lease_token == lease_token)
            .values(
                status="failed",
                lease_token=None,
                lease_expires_at=None,
                last_error=safe_error,
            )
        )
        await session.commit()
        return int(result.rowcount or 0) == 1


async def _reschedule(
    factory,
    *,
    row_id: int,
    lease_token: str,
    next_attempt_at: datetime,
    error_text: str,
) -> bool:
    safe_error = redact_sensitive_text(error_text)[:1000]
    async with factory() as session:
        result = await session.execute(
            update(AdaptWebEventOutbox)
            .where(AdaptWebEventOutbox.id == row_id)
            .where(AdaptWebEventOutbox.status == "sending")
            .where(AdaptWebEventOutbox.lease_token == lease_token)
            .values(
                status="pending",
                next_attempt_at=next_attempt_at,
                lease_token=None,
                lease_expires_at=None,
                last_error=safe_error,
            )
        )
        await session.commit()
        return int(result.rowcount or 0) == 1


async def process_adapt_web_event_outbox(
    bot=None,
    *,
    event_id: int | None = None,
    now: datetime | None = None,
    limit: int = 20,
    session_factory=None,
    api_base_url: str | None = None,
    bridge_secret: str | None = None,
) -> dict[str, int]:
    """Claim and deliver due Adapt `web_*` events to the webstore internal bridge."""
    counts = {"claimed": 0, "sent": 0, "retried": 0, "failed": 0}
    secret = (bridge_secret if bridge_secret is not None else settings.webstore_bridge_secret).strip()
    base_url = (api_base_url if api_base_url is not None else settings.webstore_api_base_url).strip().rstrip("/")
    if not secret or not base_url:
        return counts

    factory = _session_factory(session_factory)
    url = f"{base_url}/api/store/internal/adapt-event"
    ts = now or datetime.utcnow()
    max_items = 1 if event_id is not None else max(1, int(limit))

    for _ in range(max_items):
        claimed = await _claim_due_event(factory, now=ts, event_id=event_id)
        if claimed is None:
            break
        row_id, lease_token = claimed
        counts["claimed"] += 1

        async with factory() as session:
            row = await session.get(AdaptWebEventOutbox, row_id)
            if row is None or row.status != "sending" or row.lease_token != lease_token:
                continue
            event_type = row.event_type
            external_user_id = row.external_user_id
            attempts = int(row.attempts)
            payload_json = row.payload_json

        if attempts > MAX_ATTEMPTS:
            err = f"Lease expired after {MAX_ATTEMPTS} delivery attempts"
            if await _mark_failed(factory, row_id=row_id, lease_token=lease_token, error_text=err):
                counts["failed"] += 1
                if bot is not None:
                    await notify_admins_issue(
                        bot,
                        title="Не удалось доставить webhook Adapt в Webstore",
                        details=[
                            f"Событие: {event_type}",
                            f"Заказ: {external_user_id}",
                            f"Outbox ID: {row_id}",
                            f"Причина: {err}",
                        ],
                        channel="ops",
                        dedupe_key=f"adapt_web_outbox_exhausted:{row_id}",
                    )
            continue

        try:
            event_data = json.loads(payload_json)
        except Exception as exc:
            err = f"Invalid stored payload JSON: {type(exc).__name__}"
            if await _mark_failed(factory, row_id=row_id, lease_token=lease_token, error_text=err):
                counts["failed"] += 1
            continue

        http_status: int | None = None
        response_snippet = ""
        transport_error: str | None = None
        try:
            async with aiohttp.ClientSession(timeout=_BRIDGE_TIMEOUT) as http:
                async with http.post(
                    url,
                    headers={"X-Internal-Secret": secret},
                    json={"event": event_type, "data": event_data},
                ) as response:
                    http_status = int(response.status)
                    response_snippet = (await response.text())[:300]
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            transport_error = f"{type(exc).__name__}: {exc}"

        done_ts = now if now is not None else datetime.utcnow()
        if http_status is not None and 200 <= http_status < 300:
            if await _mark_sent(factory, row_id=row_id, lease_token=lease_token, now=done_ts):
                counts["sent"] += 1
            logger.info(
                "Adapt web event delivered outbox_id=%s event=%s external_user_id=%s status=%s",
                row_id,
                event_type,
                external_user_id,
                http_status,
            )
            continue

        if http_status in _PERMANENT_HTTP_STATUSES:
            err = f"HTTP {http_status}: {response_snippet}".strip()
            logger.error(
                "Adapt web event permanently rejected outbox_id=%s external_user_id=%s status=%s",
                row_id,
                external_user_id,
                http_status,
            )
            if await _mark_failed(factory, row_id=row_id, lease_token=lease_token, error_text=err):
                counts["failed"] += 1
                if bot is not None:
                    await notify_admins_issue(
                        bot,
                        title="Webstore отклонил webhook Adapt",
                        details=[
                            f"Событие: {event_type}",
                            f"Заказ: {external_user_id}",
                            f"Outbox ID: {row_id}",
                            f"HTTP статус: {http_status}",
                            f"Ответ: {response_snippet or '—'}",
                        ],
                        channel="tech",
                        dedupe_key=f"adapt_web_outbox_perm:{row_id}:{http_status}",
                    )
            continue

        # Retryable: transport error, 409 (unpaid race), 429, 5xx, or other non-permanent status.
        err = transport_error or f"HTTP {http_status}: {response_snippet}".strip()
        if attempts >= MAX_ATTEMPTS:
            logger.error(
                "Adapt web event exhausted retries outbox_id=%s external_user_id=%s attempts=%s err=%s",
                row_id,
                external_user_id,
                attempts,
                redact_sensitive_text(err),
            )
            if await _mark_failed(factory, row_id=row_id, lease_token=lease_token, error_text=err):
                counts["failed"] += 1
                if bot is not None:
                    await notify_admins_issue(
                        bot,
                        title="Исчерпаны повторы webhook Adapt в Webstore",
                        details=[
                            f"Событие: {event_type}",
                            f"Заказ: {external_user_id}",
                            f"Outbox ID: {row_id}",
                            f"Попыток: {attempts}",
                            f"Последняя ошибка: {err}",
                        ],
                        channel="ops",
                        dedupe_key=f"adapt_web_outbox_exhausted:{row_id}",
                    )
            continue

        delay = _retry_delay_for_attempt(attempts)
        next_at = done_ts + delay
        logger.warning(
            "Adapt web event retry scheduled outbox_id=%s external_user_id=%s attempt=%s/%s next_in=%ss err=%s",
            row_id,
            external_user_id,
            attempts,
            MAX_ATTEMPTS,
            int(delay.total_seconds()),
            redact_sensitive_text(err),
        )
        if await _reschedule(
            factory,
            row_id=row_id,
            lease_token=lease_token,
            next_attempt_at=next_at,
            error_text=err,
        ):
            counts["retried"] += 1

    return counts
