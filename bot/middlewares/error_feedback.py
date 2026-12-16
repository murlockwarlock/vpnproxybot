"""Last-resort user feedback and staff alerting for handler failures."""

from __future__ import annotations

import logging
from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import TelegramObject

from bot.config import settings
from bot.services.notifications import notify_admins_issue

logger = logging.getLogger(__name__)


def _is_expired_callback_error(exc: Exception) -> bool:
    """Telegram rejects callback acknowledgements after their short lifetime."""
    if not isinstance(exc, TelegramBadRequest):
        return False
    text = str(exc).lower()
    return "query is too old" in text or "query id is invalid" in text


def _is_message_not_modified_error(exc: Exception) -> bool:
    if not isinstance(exc, TelegramBadRequest):
        return False
    return "message is not modified" in str(exc).lower()


def _is_network_transport_error(exc: Exception) -> bool:
    """Detect transient Telegram network transport errors (connection reset, timeouts, drops)."""
    from aiogram.exceptions import (
        TelegramForbiddenError,
        TelegramNetworkError,
        TelegramRetryAfter,
        TelegramServerError,
    )
    if isinstance(exc, (TelegramNetworkError, TelegramServerError, TelegramRetryAfter, TelegramForbiddenError)):
        return True
    text = str(exc).lower()
    network_keywords = (
        "connection reset by peer",
        "clientoserror",
        "serverdisconnectederror",
        "clientconnectorerror",
        "timeout",
        "cannot connect to host",
        "event loop is closed",
        "bot was blocked by the user",
        "user is deactivated",
        "chat not found",
    )
    return any(kw in text for kw in network_keywords)


class ErrorFeedbackMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        try:
            return await handler(event, data)
        except Exception as exc:
            callback = getattr(event, "callback_query", None)
            if callback is not None and _is_expired_callback_error(exc):
                # This commonly happens when an update was queued across a restart.  It is
                # not an application incident and often occurs after the useful edit/send
                # has already completed, so avoid misleading the user and paging staff.
                logger.warning("Ignored expired Telegram callback: %s", exc)
                return None
            if callback is not None and _is_message_not_modified_error(exc):
                logger.warning("Ignored unchanged Telegram message edit: %s", exc)
                try:
                    await callback.answer()
                except Exception:
                    pass
                return None
            if _is_network_transport_error(exc):
                logger.warning("Transient network/Telegram transport error during update: %s", exc)
                if callback is not None:
                    try:
                        await callback.answer()
                    except Exception:
                        pass
                return None
            logger.exception("Unhandled Telegram update error")
            message = getattr(event, "message", None)
            support = settings.support_username or "поддержку"
            user_text = (
                "Не удалось завершить действие. Повторите попытку чуть позже.\n"
                f"Если оплата уже прошла или вопрос срочный, напишите в поддержку {support}."
            )

            if callback is not None:
                try:
                    await callback.answer()
                except Exception:
                    pass
                try:
                    if callback.message:
                        await callback.message.answer(user_text)
                except Exception:
                    pass
            elif message is not None:
                try:
                    await message.answer(user_text)
                except Exception:
                    pass

            bot = data.get("bot")
            if bot is not None:
                try:
                    user = callback.from_user if callback is not None else getattr(message, "from_user", None)
                    await notify_admins_issue(
                        bot,
                        title="Ошибка обработчика Telegram",
                        details=[
                            f"Пользователь: {getattr(user, 'id', '—')}",
                            f"Тип события: {type(event).__name__}",
                            f"Ошибка: {type(exc).__name__}: {exc}",
                        ],
                        channel="tech",
                        dedupe_key=f"tg_handler:{type(event).__name__}:{type(exc).__name__}",
                    )
                except Exception:
                    logger.exception("Failed to notify staff about Telegram handler error")
            return None
