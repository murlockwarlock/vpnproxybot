"""Shared alert redaction and deterministic deduplication for bot and webstore."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import re
import time
from typing import Any, Callable

from bot.services.adapt_api import sanitize_proxy_url_text

# SQLAlchemy appends `[parameters: (...)]` or `[parameters: {...}]` to DB errors,
# often containing emails, subscription URLs, and account identifiers.
_SQLA_PARAMS_RE = re.compile(
    r"\[parameters:\s*[\s\S]*?\](?=\s*(?:\(Background on this error|\r?\n|$))"
)
_SQLA_PARAMS_TRUNCATED_RE = re.compile(r"(?m)^\[parameters:.*$")
_TELEGRAM_BOT_TOKEN_RE = re.compile(r"\bbot\d{6,}:[A-Za-z0-9_-]{20,}\b")
_MIRROR_SUB_URL_RE = re.compile(r"(/vpnbot/(?:adapt|vhq)-sub/)[^\s\"'&<>)\]]+", re.IGNORECASE)
_ADAPT_UPSTREAM_SUB_URL_RE = re.compile(
    r"(https?://network-api\.adaptgroup\.app/sub/)[^\s\"'&<>)\]]+", re.IGNORECASE
)
_VHQ_UPSTREAM_SUB_URL_RE = re.compile(
    r"(https?://sub\.vhq-connect\.online/)[^\s\"'&<>)\]]+", re.IGNORECASE
)
_ADAPT_USERNAME_RE = re.compile(
    r"\badapt_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")


def redact_sensitive_text(text: Any) -> str:
    """Remove credentials, tokens, SQL parameters, emails, and subscription URLs."""
    cleaned = sanitize_proxy_url_text(text)
    cleaned = _SQLA_PARAMS_RE.sub("[parameters: <redacted>]", cleaned)
    cleaned = _SQLA_PARAMS_TRUNCATED_RE.sub("[parameters: <redacted>]", cleaned)
    cleaned = _TELEGRAM_BOT_TOKEN_RE.sub("bot<redacted>", cleaned)
    cleaned = _MIRROR_SUB_URL_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _ADAPT_UPSTREAM_SUB_URL_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _VHQ_UPSTREAM_SUB_URL_RE.sub(r"\1<redacted>", cleaned)
    cleaned = _ADAPT_USERNAME_RE.sub("adapt_<redacted>", cleaned)
    cleaned = _EMAIL_RE.sub("<redacted-email>", cleaned)
    return cleaned


@dataclass
class _AlertBucket:
    last_sent_at: float
    suppressed: int = 0


DedupeRevertToken = tuple[str, _AlertBucket | None]


class AlertDeduplicator:
    """Bounded cooldown gate keyed by explicit `(channel, signature)` pairs.

    Callers supply deterministic signatures directly rather than relying on
    message-text heuristics. When a send fails, call :meth:`revert` with the
    returned token so the next attempt is not silenced for the cooldown window.
    """

    def __init__(
        self,
        *,
        default_cooldown_seconds: float = 600.0,
        max_entries: int = 512,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.default_cooldown_seconds = float(default_cooldown_seconds)
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self._buckets: OrderedDict[str, _AlertBucket] = OrderedDict()

    @staticmethod
    def _key(channel: str, signature: str) -> str:
        raw = f"{channel}\0{signature}".encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def acquire(
        self,
        channel: str,
        signature: str,
        *,
        cooldown_seconds: float | None = None,
    ) -> tuple[bool, int, DedupeRevertToken | None]:
        """Return `(allowed, suppressed_since_last, revert_token)`."""
        cooldown = (
            self.default_cooldown_seconds
            if cooldown_seconds is None
            else max(0.0, float(cooldown_seconds))
        )
        key = self._key(channel, signature)
        now = float(self._clock())
        existing = self._buckets.get(key)

        if existing is not None and cooldown > 0 and (now - existing.last_sent_at) < cooldown:
            existing.suppressed += 1
            self._buckets.move_to_end(key)
            return False, 0, None

        previous = (
            _AlertBucket(last_sent_at=existing.last_sent_at, suppressed=existing.suppressed)
            if existing is not None
            else None
        )
        suppressed = existing.suppressed if existing is not None else 0
        self._buckets[key] = _AlertBucket(last_sent_at=now, suppressed=0)
        self._buckets.move_to_end(key)
        while len(self._buckets) > self.max_entries:
            self._buckets.popitem(last=False)
        return True, suppressed, (key, previous)

    def revert(self, token: DedupeRevertToken | None) -> None:
        """Restore the bucket state recorded before a failed delivery attempt."""
        if token is None:
            return
        key, previous = token
        if previous is None:
            self._buckets.pop(key, None)
        else:
            self._buckets[key] = previous
            self._buckets.move_to_end(key)

    def clear(self) -> None:
        self._buckets.clear()

    def __len__(self) -> int:
        return len(self._buckets)


default_alert_deduplicator = AlertDeduplicator()
