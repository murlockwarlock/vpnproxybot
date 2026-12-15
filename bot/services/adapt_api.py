"""Client for the Adapt Group VPN API.

Docs: https://docs.adaptgroup.pro/
Base URL: https://network-api.adaptgroup.app
Auth: X-Api-Key header + api_key_id in request body.
Rate limit: 100 req/60s per api_key.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import Any
from urllib.parse import urlparse

import aiohttp

logger = logging.getLogger(__name__)

_TIMEOUT = aiohttp.ClientTimeout(total=20, sock_connect=5)
_DEFAULT_BASE_URL = "https://network-api.adaptgroup.app"
ADAPT_MIN_CUSTOM_RENEW_DAYS = 3
_PROXY_ENV_NAMES = ("ADAPT_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
_DISABLED_PROXY_VALUES = {"none", "off", "direct", "false", "0"}
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_PROXY_CREDS_RE = re.compile(
    r"(https?|socks[45]h?)://[^:@/\s'\"<>]+:[^@/\s'\"<>]+@",
    re.IGNORECASE,
)


def sanitize_proxy_url_text(text: Any) -> str:
    """Redact embedded proxy credentials (user:pass@) from error/log text."""
    return _PROXY_CREDS_RE.sub(r"\1://<redacted>@", str(text))


def get_adapt_proxy(target_url: str | None = None) -> str | None:
    """Return outbound HTTP proxy URL for Adapt requests when configured."""
    if target_url:
        host = (urlparse(target_url).hostname or "").lower()
        if host in _LOOPBACK_HOSTS:
            return None
    for env_name in _PROXY_ENV_NAMES:
        raw = os.getenv(env_name, "").strip().strip('"').strip("'")
        if not raw:
            continue
        if raw.lower() in _DISABLED_PROXY_VALUES:
            return None
        return raw
    return None


def _is_guaranteed_presend_proxy_error(
    exc: BaseException,
    *,
    proxy_url: str | None,
    url: str,
) -> bool:
    """Return True only when aiohttp failed strictly before sending the HTTPS request.

    For an HTTPS target behind an HTTP proxy, aiohttp sends ``CONNECT host:443``
    before starting the TLS handshake:
    - ``ClientProxyConnectionError`` means TCP connect to the proxy itself failed.
    - ``ClientHttpProxyError`` means the proxy returned non-200 to ``CONNECT``
      (e.g. 503 when the relay dial timed out), so TLS and the HTTP POST never started.
    Timeouts and mid-stream disconnects remain strictly False (fail-closed).
    """
    if not proxy_url:
        return False
    if isinstance(exc, aiohttp.ClientProxyConnectionError):
        return True
    if isinstance(exc, aiohttp.ClientHttpProxyError) and url.lower().startswith("https://"):
        return True
    return False


def can_upgrade_after_minimum_custom_renew(
    current_plan: dict[str, Any] | None,
    target_plan: dict[str, Any] | None,
) -> bool:
    """Return whether target_plan is an eligible Adapt upgrade from current_plan."""
    from bot.services.subscription_semantics import is_adapt_provider_upgrade_eligible

    return is_adapt_provider_upgrade_eligible(current_plan, target_plan)


class AdaptAPIError(RuntimeError):
    """Raised when Adapt API returns an error response."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        pre_send: bool = False,
    ) -> None:
        super().__init__(sanitize_proxy_url_text(message))
        self.status = status
        self.pre_send = bool(pre_send)


class AdaptAPI:
    """Adapt Group VPN API client."""

    def __init__(
        self,
        *,
        api_id: int | None = None,
        api_key: str | None = None,
        base_url: str | None = None,
    ) -> None:
        if api_id is not None:
            self.api_id = api_id
        else:
            raw_id = os.getenv("ADAPT_API_ID")
            if raw_id:
                try:
                    self.api_id = int(raw_id)
                except ValueError:
                    self.api_id = 0
            else:
                try:
                    from bot.config import settings
                    self.api_id = int(getattr(settings, "adapt_api_id", 0) or 0)
                except Exception:
                    self.api_id = 0

        if api_key is not None:
            self.api_key = api_key.strip()
        else:
            raw_key = os.getenv("ADAPT_API_KEY", "").strip()
            if raw_key:
                self.api_key = raw_key
            else:
                try:
                    from bot.config import settings
                    self.api_key = str(getattr(settings, "adapt_api_key", "") or "").strip()
                except Exception:
                    self.api_key = ""

        self.base_url = (
            base_url if base_url is not None else os.getenv("ADAPT_BASE_URL", _DEFAULT_BASE_URL)
        ).strip().rstrip("/")

    @property
    def enabled(self) -> bool:
        return bool(self.api_id and self.api_key and self.base_url)

    # ── Balance ────────────────────────────────────────────────────────────

    async def get_balance(self) -> dict[str, Any]:
        """Return the current integration balance in USD.
        
        Docs: https://docs.adaptgroup.pro/docs/api-vpn/check-balance
        """
        return await self._post("/balance/check", {}, retry_safe=True)

    # ── Plans ──────────────────────────────────────────────────────────────

    async def list_plans(self) -> list[dict[str, Any]]:
        """Return all plans for this integration."""
        data = await self._post("/plans/list", {}, retry_safe=True)
        return data.get("plans") or []

    # ── Subscription lifecycle ─────────────────────────────────────────────

    async def create_subscription(
        self,
        plan_uuid: str,
        *,
        external_user_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a new subscription for the given plan.

        Returns CreateSubscriptionResponse:
          subscription_uuid, subscription_url, plan_uuid, end_date, devices, days,
          traffic_limit_bytes, balance.
        """
        payload: dict[str, Any] = {"plan_uuid": plan_uuid}
        if external_user_id:
            payload["external_user_id"] = external_user_id
        return await self._post("/subs/create", payload)

    async def renew_subscription(self, subscription_uuid: str) -> dict[str, Any]:
        """Renew subscription for another plan period.

        Returns RenewSubscriptionResponse with new end_date.
        """
        return await self._post("/subs/renew", {"subscription_uuid": subscription_uuid})

    async def renew_subscription_custom(self, subscription_uuid: str, custom_days: int) -> dict[str, Any]:
        """Renew subscription for a custom number of days.
        
        Returns RenewSubscriptionCustomResponse with new end_date and total_price.
        """
        if custom_days < ADAPT_MIN_CUSTOM_RENEW_DAYS:
            raise ValueError(
                f"Adapt custom renewal requires at least {ADAPT_MIN_CUSTOM_RENEW_DAYS} days"
            )
        return await self._post(
            "/subs/renew/custom",
            {"subscription_uuid": subscription_uuid, "custom_days": custom_days},
        )

    async def freeze_subscription(self, subscription_uuid: str) -> dict[str, Any]:
        """Pause the subscription countdown.

        Returns FreezeSubscriptionResponse with frozen_at timestamp.
        """
        return await self._post("/subs/freeze", {"subscription_uuid": subscription_uuid})

    async def unfreeze_subscription(self, subscription_uuid: str) -> dict[str, Any]:
        """Resume a frozen subscription.

        Returns UnfreezeSubscriptionResponse with new end_date.
        """
        return await self._post("/subs/unfreeze", {"subscription_uuid": subscription_uuid})

    async def upgrade_subscription(
        self, subscription_uuid: str, new_plan_uuid: str
    ) -> dict[str, Any]:
        """Change active subscription plan and start the new plan's full period from now.

        Formula: upgrade_price = new_plan_price - (old_plan_price / old_plan_days) * remaining_days.
        Returns UpgradeSubscriptionResponse with end_date, upgrade_price, and new devices count.
        """
        return await self._post(
            "/subs/upgrade",
            {"subscription_uuid": subscription_uuid, "new_plan_uuid": new_plan_uuid},
        )

    async def purchase_traffic(
        self, subscription_uuid: str, gb_amount: int
    ) -> dict[str, Any]:
        """Purchase additional traffic GB for a traffic-limited subscription.

        Returns PurchaseTrafficResponse with total_price and additional_bytes.
        """
        return await self._post(
            "/subs/traffic",
            {"subscription_uuid": subscription_uuid, "gb_amount": gb_amount},
        )

    async def get_status(self, subscription_uuid: str) -> dict[str, Any]:
        """Fetch current subscription status.

        Returns SubscriptionStatusResponse with is_active, is_frozen, end_date,
        used_traffic_bytes, traffic_limit_bytes, etc.
        """
        return await self._post("/subs/status", {"subscription_uuid": subscription_uuid}, retry_safe=True)

    async def get_devices(self, subscription_uuid: str) -> list[dict[str, Any]]:
        """Return list of registered devices for this subscription."""
        data = await self._post("/subs/devices", {"subscription_uuid": subscription_uuid}, retry_safe=True)
        return data.get("devices") or []

    async def delete_device(self, subscription_uuid: str, device_id: int) -> bool:
        """Remove a registered device by its ID. Returns True on success."""
        data = await self._post(
            "/subs/devices/delete",
            {"subscription_uuid": subscription_uuid, "device_id": device_id},
        )
        return bool(data.get("success"))

    # ── Internal ───────────────────────────────────────────────────────────

    async def _post_once_with_proxy_connect_recovery(
        self,
        *,
        path: str,
        url: str,
        body: dict[str, Any],
        headers: dict[str, str],
        proxy_url: str | None,
    ) -> dict[str, Any]:
        """Send one POST attempt, retrying only strictly pre-send proxy CONNECT failures.

        When a proxy is configured, allows 2 proxy attempts plus 1 direct fallback
        only if every earlier attempt failed before the HTTPS CONNECT tunnel opened
        (zero bytes sent to Adapt). Any error once a tunnel may have been opened
        propagates immediately without retry.
        """
        routes: list[tuple[str | None, float]] = (
            [(proxy_url, 0.0), (proxy_url, 0.5), (None, 0.2)]
            if proxy_url
            else [(None, 0.0)]
        )
        last_presend_exc: AdaptAPIError | None = None

        for idx, (route_proxy, delay) in enumerate(routes, 1):
            if delay > 0:
                await asyncio.sleep(delay)
            post_kwargs: dict[str, Any] = {"json": body, "headers": headers}
            if route_proxy:
                post_kwargs["proxy"] = route_proxy
            try:
                async with aiohttp.ClientSession(timeout=_TIMEOUT) as http:
                    async with http.post(url, **post_kwargs) as resp:
                        try:
                            data = await resp.json(content_type=None)
                        except Exception:
                            text = (await resp.text()).strip() or "Empty response"
                            raise AdaptAPIError(text, status=resp.status) from None

                        if resp.status >= 400:
                            detail = (
                                data.get("detail")
                                if isinstance(data, dict)
                                else str(data)
                            ) or f"HTTP {resp.status}"
                            raise AdaptAPIError(detail, status=resp.status)

                        if isinstance(data, dict) and not data.get("success", True):
                            detail = data.get("message") or "Unknown Adapt API error"
                            raise AdaptAPIError(detail, status=resp.status)

                        return data
            except (aiohttp.ClientProxyConnectionError, aiohttp.ClientHttpProxyError) as exc:
                if not _is_guaranteed_presend_proxy_error(exc, proxy_url=route_proxy, url=url):
                    raise
                if isinstance(exc, aiohttp.ClientHttpProxyError):
                    msg = f"Adapt proxy CONNECT failed (HTTP {exc.status}): {sanitize_proxy_url_text(exc.message)}"
                else:
                    msg = f"Adapt proxy connection failed: {sanitize_proxy_url_text(exc)}"
                logger.warning(
                    "Adapt API pre-send proxy error path=%s attempt=%d/%d: %s",
                    path,
                    idx,
                    len(routes),
                    msg,
                )
                last_presend_exc = AdaptAPIError(msg, pre_send=True)
                continue
            except aiohttp.ClientConnectorError as exc:
                if proxy_url is not None and route_proxy is None:
                    raise AdaptAPIError(
                        f"Adapt direct fallback connect failed: {sanitize_proxy_url_text(exc)}",
                        pre_send=True,
                    ) from exc
                raise

        assert last_presend_exc is not None
        raise last_presend_exc

    async def _post(
        self,
        path: str,
        payload: dict[str, Any],
        *,
        retry_safe: bool = False,
    ) -> dict[str, Any]:
        if not self.enabled:
            raise AdaptAPIError("Adapt API is not configured (missing api_id or api_key)")

        body = {"api_key_id": self.api_id, **payload}
        headers = {
            "X-Api-Key": self.api_key,
            "Content-Type": "application/json",
        }
        url = f"{self.base_url}{path}"
        proxy_url = get_adapt_proxy(url)

        attempts = 3 if retry_safe else 1
        for attempt in range(1, attempts + 1):
            try:
                return await self._post_once_with_proxy_connect_recovery(
                    path=path,
                    url=url,
                    body=body,
                    headers=headers,
                    proxy_url=proxy_url,
                )
            except AdaptAPIError as exc:
                if attempt >= attempts or (
                    not exc.pre_send and exc.status not in {429, 500, 502, 503, 504}
                ):
                    raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt >= attempts:
                    raise AdaptAPIError(
                        f"Adapt transport error: {sanitize_proxy_url_text(exc)}"
                    ) from exc
            await asyncio.sleep(float(attempt))

        raise AdaptAPIError("Adapt request failed")
