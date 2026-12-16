"""Notification helpers used by the scheduler and payment handlers."""

from __future__ import annotations

import html
import asyncio
import logging

from aiogram import Bot

from bot.config import settings
from bot.services.adapt_api import sanitize_proxy_url_text
from bot.services.alert_routing import (
    AlertDeduplicator,
    default_alert_deduplicator,
    redact_sensitive_text,
)

logger = logging.getLogger(__name__)


async def _send_admin_text(
    bot: Bot,
    text: str,
    *,
    recipient_ids: list[int] | set[int] | None = None,
) -> bool:
    if recipient_ids is None:
        admin_ids = set(settings.admin_ids)
        admin_ids.update(settings.owner_ids)
        admin_ids.update(settings.support_agent_ids)
    else:
        admin_ids = {int(item) for item in recipient_ids if item}
    if not admin_ids:
        logger.warning("No admin IDs configured for admin notification")
        return False

    sent = 0
    failed = 0
    for admin_id in admin_ids:
        for attempt in range(1, 4):
            try:
                await bot.send_message(admin_id, text, parse_mode="HTML")
                sent += 1
                break
            except Exception as e:
                retry_after = float(getattr(e, "retry_after", 0) or 0)
                logger.warning("Failed to notify admin %s attempt=%s: %s", admin_id, attempt, e)
                if attempt == 3:
                    failed += 1
                    break
                await asyncio.sleep(min(retry_after or attempt, 5.0))
    logger.info("Admin notification finished: sent=%s failed=%s", sent, failed)
    return sent > 0


async def notify_staff_text(bot: Bot, text: str) -> bool:
    """Send a preformatted operational message to all staff with retries."""
    return await _send_admin_text(bot, text)


async def notify_expiring(bot: Bot, user_id: int, text: str, reply_markup=None) -> bool:
    """Send an expiry warning to a user. Returns True if successful."""
    for attempt in range(1, 4):
        try:
            await bot.send_message(user_id, text, parse_mode="HTML", reply_markup=reply_markup)
            return True
        except Exception as e:
            logger.warning("Failed to notify user %s attempt=%s: %s", user_id, attempt, e)
            if attempt < 3:
                await asyncio.sleep(min(float(getattr(e, "retry_after", 0) or attempt), 5.0))
    return False


async def notify_expired(bot: Bot, user_id: int, text: str, reply_markup=None) -> bool:
    """Send an expiry notification. Returns True if successful."""
    return await notify_expiring(bot, user_id, text, reply_markup=reply_markup)


def _format_rub(value: float) -> str:
    return f"{float(value):.2f}".rstrip("0").rstrip(".")


def _build_admin_payment_text(
    *,
    telegram_id: int,
    full_name: str,
    username: str | None,
    amount_rub: float,
    tariff_label: str,
    method: str,
    platform: str,
    price_rub: float | None = None,
) -> str:
    uname = f"@{username}" if username else "—"
    title = "💎 <b>Оплата с баланса!</b>" if "баланс" in method.lower() else "💰 <b>Новая оплата!</b>"
    price = float(amount_rub if price_rub is None else price_rub)
    return (
        f"{title}\n\n"
        f"👤 {full_name} (<code>{telegram_id}</code>, {uname})\n"
        f"🛒 Тариф: <b>{tariff_label}</b>\n"
        f"💵 Стоимость: <b>{_format_rub(price)} ₽</b>\n"
        f"💳 Оплачено: <b>{_format_rub(amount_rub)} ₽</b>\n"
        f"💳 Способ: {method}\n"
        f"📱 Платформа: {platform}"
    )


async def notify_admins_payment(
    bot: Bot,
    telegram_id: int,
    full_name: str,
    username: str | None,
    amount_rub: float,
    tariff_label: str,
    method: str,
    platform: str,
    price_rub: float | None = None,
) -> None:
    """Notify all admins about a completed payment."""
    from bot.database import async_session
    from bot.models import BotSettings

    async with async_session() as session:
        row = await session.get(BotSettings, "notify_admins_payment")
        if row and row.value == "0":
            logger.info(
                "Admin payment notifications disabled: telegram_id=%s amount_rub=%.2f tariff=%s method=%s",
                telegram_id,
                amount_rub,
                tariff_label,
                method,
            )
            return  # disabled

    text = _build_admin_payment_text(
        telegram_id=telegram_id,
        full_name=full_name,
        username=username,
        amount_rub=amount_rub,
        tariff_label=tariff_label,
        method=method,
        platform=platform,
        price_rub=price_rub,
    )
    if not settings.notification_recipient_ids:
        logger.warning(
            "No ADMIN_IDS configured for payment notification: telegram_id=%s amount_rub=%.2f tariff=%s",
            telegram_id,
            amount_rub,
            tariff_label,
        )
        return

    logger.info(
        "Sending admin payment notifications: telegram_id=%s amount_rub=%.2f tariff=%s method=%s admins=%s",
        telegram_id,
        amount_rub,
        tariff_label,
        method,
        settings.notification_recipient_ids,
    )
    await _send_admin_text(bot, text)


async def notify_admins_issue(
    bot: Bot,
    *,
    title: str,
    details: list[str],
    channel: str = "ops",
    dedupe_key: str | None = None,
    cooldown_seconds: float | None = None,
    deduplicator: AlertDeduplicator | None = None,
) -> bool:
    """Broadcast an operational (`ops`) or technical (`tech`) issue to staff."""
    if channel not in ("ops", "tech"):
        raise ValueError(f"Unsupported alert channel: {channel!r}")

    is_tech = channel == "tech"
    recipients = (
        settings.tech_alert_recipient_ids
        if is_tech
        else settings.notification_recipient_ids
    )
    signature = dedupe_key if dedupe_key is not None else (title if is_tech else None)
    gate = deduplicator or default_alert_deduplicator
    suppressed = 0
    revert_token = None
    if signature is not None:
        allowed, suppressed, revert_token = gate.acquire(
            f"bot_{channel}",
            signature,
            cooldown_seconds=cooldown_seconds,
        )
        if not allowed:
            logger.info(
                "Bot alert suppressed by cooldown channel=%s signature=%s",
                channel,
                signature,
            )
            return False

    sanitizer = redact_sensitive_text if is_tech else sanitize_proxy_url_text
    safe_title = sanitizer(title)
    safe_details = [html.escape(sanitizer(line)) for line in details if line]
    text = f"🚨 <b>{html.escape(safe_title)}</b>"
    if safe_details:
        text += "\n\n" + "\n".join(safe_details)
    if suppressed > 0:
        text += f"\n\n<i>(+{suppressed} аналогичных пропущено)</i>"

    sent = await _send_admin_text(bot, text, recipient_ids=recipients)
    if not sent and revert_token is not None:
        gate.revert(revert_token)
    return sent
