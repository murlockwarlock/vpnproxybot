"""Telegram alerts for webstore runtime failures."""

from __future__ import annotations

import html
import logging
import traceback

from bot.services.alert_routing import (
    AlertDeduplicator,
    default_alert_deduplicator,
    redact_sensitive_text,
)
from webstore.config import settings
from webstore.telegram_notify import send_telegram_notifications

logger = logging.getLogger(__name__)


async def notify_webstore_error(
    title: str,
    *,
    details: list[str] | None = None,
    exc: BaseException | None = None,
    dedupe_key: str | None = None,
    cooldown_seconds: float | None = None,
    deduplicator: AlertDeduplicator | None = None,
) -> bool:
    recipients = settings.tech_alert_recipient_ids
    if not settings.admin_bot_token or not recipients:
        logger.warning("Webstore alert skipped: admin bot token or admin ids are not configured")
        return False

    gate = deduplicator or default_alert_deduplicator
    signature = (
        dedupe_key
        if dedupe_key is not None
        else f"{title}:{type(exc).__name__ if exc is not None else 'none'}"
    )
    allowed, suppressed, revert_token = gate.acquire(
        "webstore_tech",
        signature,
        cooldown_seconds=cooldown_seconds,
    )
    if not allowed:
        logger.info("Webstore runtime alert suppressed by cooldown signature=%s", signature)
        return False

    safe_title = redact_sensitive_text(title)
    lines = [
        f"🚨 <b>{html.escape(safe_title)}</b>",
        "",
        f"Сайт: <b>{html.escape(settings.site_name)}</b>",
        f"URL: <code>{html.escape(settings.subscription_base_url)}</code>",
        f"Порт: <code>{settings.port}</code>",
    ]
    if details:
        lines.append("")
        lines.extend(html.escape(redact_sensitive_text(item)) for item in details if item)
    if exc is not None:
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        safe_tb = redact_sensitive_text(tb)
        lines.extend(["", "<b>Exception:</b>", f"<pre>{html.escape(safe_tb[-2500:])}</pre>"])
    if suppressed > 0:
        lines.extend(["", f"<i>(+{suppressed} аналогичных пропущено)</i>"])

    delivered = await send_telegram_notifications(
        settings.admin_bot_token,
        recipients,
        "\n".join(lines),
        disable_web_page_preview=True,
    )
    if delivered == 0:
        gate.revert(revert_token)
        logger.warning("Webstore runtime alert was not delivered")
        return False
    return True
