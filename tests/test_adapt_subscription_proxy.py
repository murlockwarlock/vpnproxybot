"""Tests for adapt_subscription_proxy.py."""

from __future__ import annotations

import base64
from unittest.mock import AsyncMock, MagicMock, patch, PropertyMock

import pytest

from bot.services.adapt_subscription_proxy import (
    _ADAPT_UPSTREAM_BASE,
    build_adapt_mirror_url,
)


# ── build_adapt_mirror_url ────────────────────────────────────────────────────

def test_build_adapt_mirror_url_with_settings(tmp_path):
    """Should produce branded URL when settings are configured."""
    with patch("bot.services.adapt_subscription_proxy.settings") as mock_settings:
        mock_settings.base_webhook_url = "https://darimiru.ru"
        mock_settings.subscription_base_url = "https://darimiru.ru"
        mock_settings.webhook_path_prefix = "/vpnbot"
        uuid = "my-adapt-uuid"
        url = build_adapt_mirror_url(uuid)
    assert url == "https://darimiru.ru/vpnbot/adapt-sub/my-adapt-uuid"


def test_build_adapt_mirror_url_empty_base():
    """Falls back to upstream URL when base is not configured."""
    with patch("bot.services.adapt_subscription_proxy.settings") as mock_settings:
        mock_settings.base_webhook_url = ""
        mock_settings.subscription_base_url = ""
        mock_settings.webhook_path_prefix = ""
        uuid = "my-adapt-uuid"
        url = build_adapt_mirror_url(uuid)
    assert url == f"{_ADAPT_UPSTREAM_BASE}/my-adapt-uuid"


def test_build_adapt_mirror_url_empty_uuid():
    """Falls back when UUID is empty."""
    with patch("bot.services.adapt_subscription_proxy.settings") as mock_settings:
        mock_settings.base_webhook_url = "https://darimiru.ru"
        mock_settings.subscription_base_url = "https://darimiru.ru"
        mock_settings.webhook_path_prefix = "/vpnbot"
        url = build_adapt_mirror_url("")
    assert url == f"{_ADAPT_UPSTREAM_BASE}/"


def test_build_adapt_mirror_url_no_prefix():
    """Works without a prefix."""
    with patch("bot.services.adapt_subscription_proxy.settings") as mock_settings:
        mock_settings.base_webhook_url = "https://darimiru.ru"
        mock_settings.subscription_base_url = "https://darimiru.ru"
        mock_settings.webhook_path_prefix = ""
        url = build_adapt_mirror_url("uuid-123")
    assert url == "https://darimiru.ru/adapt-sub/uuid-123"


def test_build_adapt_mirror_url_base_already_includes_prefix():
    """Avoids double prefix insertion."""
    with patch("bot.services.adapt_subscription_proxy.settings") as mock_settings:
        mock_settings.base_webhook_url = "https://darimiru.ru/vpnbot"
        mock_settings.subscription_base_url = "https://darimiru.ru"
        mock_settings.webhook_path_prefix = "/vpnbot"
        url = build_adapt_mirror_url("uuid-456")
    # base already ends with /vpnbot, so prefix_clean should not be appended again
    assert url == "https://darimiru.ru/vpnbot/adapt-sub/uuid-456"
    assert url.count("/vpnbot") == 1


# ── inject_adapt_devices_manager ──────────────────────────────────────────────

def test_inject_adapt_devices_manager_with_devices():
    from bot.services.adapt_subscription_proxy import inject_adapt_devices_manager

    base_html = """<!DOCTYPE html>
<html>
<head>
<style>
body { background: #000; }
</style>
</head>
<body>
<div class="main">
    <div class="card">
        <div class="card-label">Устройства</div>
        <div class="devices-row">
            <span class="devices-count">1</span>
        </div>
    </div>
    <div class="card">Happ</div>
</div>
<div class="footer"></div>
</body>
</html>""".encode("utf-8")

    devices = [
        {
            "id": 42705,
            "name": "SM-A546E",
            "device_os": "Android",
            "os_version": "15",
            "ip_address": "127.0.0.1",
            "first_seen": "2026-09-26T06:13:00.784446",
            "last_seen": "2026-09-26T07:13:53.753405",
        }
    ]

    out_bytes = inject_adapt_devices_manager(base_html, "test-uuid-1234", devices)
    out_html = out_bytes.decode("utf-8")

    assert "devices-manager-card" in out_html
    assert "dev-header" in out_html
    assert "Устройства" in out_html
    assert "SM-A546E" in out_html
    assert "Android • 15 • 127.0.0.1" in out_html
    assert "Первый вход:" in out_html
    assert "Последний вход:" in out_html
    assert "promptDeleteDev(42705" in out_html
    assert "devModalOverlay" in out_html
    assert "/devices/delete" in out_html
    assert "quick-actions-card" in out_html
    assert "Продлить подписку" in out_html
    assert "Привязать Telegram" in out_html
    assert "quickReferralAuthenticated" in out_html
    assert "quickReferralAnonymous" in out_html
    assert out_html.index("quick-actions-card") < out_html.index('card-label">Устройства')
    assert "/renew?key=test-uuid-1234" in out_html


def test_inject_adapt_devices_manager_empty():
    from bot.services.adapt_subscription_proxy import inject_adapt_devices_manager

    base_html = """<!DOCTYPE html><html><head><style></style></head><body>
<div class="main">
    <div class="card">
        <div class="card-label">Устройства</div>
        <div>0</div>
    </div>
</div>
<div class="footer"></div>
</body></html>""".encode("utf-8")

    out_bytes = inject_adapt_devices_manager(base_html, "test-uuid-empty", [])
    out_html = out_bytes.decode("utf-8")

    assert "devices-manager-card" in out_html
    assert "Нет подключенных устройств" in out_html
    assert "dev-count-pill\">0</span>" in out_html
    assert out_html.index("quick-actions-card") < out_html.index('card-label">Устройства')


# ── fetch_adapt_mirror_payload proxy routing & retries ────────────────────────

def _clear_proxy_env(monkeypatch):
    for key in ("ADAPT_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        monkeypatch.delenv(key, raising=False)


class _StubResp:
    def __init__(self, status=200, body=b"ok", headers=None):
        self.status = status
        self._body = body
        self.headers = headers or {"Content-Type": "text/plain; charset=utf-8"}

    async def read(self):
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _StubSessionFactory:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def __call__(self, *args, **kwargs):
        factory = self
        timeout = kwargs.get("timeout")

        class _Sess:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            def get(self, url, **get_kwargs):
                factory.calls.append((url, dict(get_kwargs), timeout))
                outcome = factory.outcomes.pop(0)
                if isinstance(outcome, BaseException):
                    class _RaiseCM:
                        async def __aenter__(self):
                            raise outcome

                        async def __aexit__(self, exc_type, exc, tb):
                            return False
                    return _RaiseCM()
                return outcome

        return _Sess()


@pytest.mark.asyncio
async def test_fetch_adapt_mirror_payload_uses_https_proxy(monkeypatch):
    from bot.services import adapt_subscription_proxy

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://user:secret@127.0.0.1:3128")
    factory = _StubSessionFactory([_StubResp(200, b"payload")])

    with patch.object(adapt_subscription_proxy.aiohttp, "ClientSession", factory):
        status, body, _ = await adapt_subscription_proxy.fetch_adapt_mirror_payload(
            "00000000-0000-0000-0000-000000000001"
        )

    assert status == 200
    assert body == b"payload"
    assert len(factory.calls) == 1
    assert factory.calls[0][1]["proxy"] == "http://user:secret@127.0.0.1:3128"


@pytest.mark.asyncio
async def test_fetch_adapt_mirror_payload_omits_proxy_when_disabled(monkeypatch):
    from bot.services import adapt_subscription_proxy

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
    monkeypatch.setenv("ADAPT_PROXY", "direct")
    factory = _StubSessionFactory([_StubResp(200, b"payload")])

    with patch.object(adapt_subscription_proxy.aiohttp, "ClientSession", factory):
        status, body, _ = await adapt_subscription_proxy.fetch_adapt_mirror_payload(
            "00000000-0000-0000-0000-000000000002"
        )

    assert status == 200
    assert body == b"payload"
    assert "proxy" not in factory.calls[0][1]


@pytest.mark.asyncio
async def test_fetch_adapt_mirror_payload_retries_proxy_once_on_timeout_without_leaking_creds(
    monkeypatch, caplog
):
    import asyncio
    import logging
    from bot.services import adapt_subscription_proxy

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://proxyuser:supersecretpass@127.0.0.1:3128")
    factory = _StubSessionFactory([asyncio.TimeoutError(), _StubResp(200, b"recovered")])

    with caplog.at_level(logging.WARNING):
        with patch.object(adapt_subscription_proxy.aiohttp, "ClientSession", factory):
            status, body, _ = await adapt_subscription_proxy.fetch_adapt_mirror_payload(
                "00000000-0000-0000-0000-000000000003"
            )

    assert status == 200
    assert body == b"recovered"
    assert len(factory.calls) == 2
    assert all(c[1]["proxy"] == "http://proxyuser:supersecretpass@127.0.0.1:3128" for c in factory.calls)
    assert "supersecretpass" not in caplog.text
    assert "proxyuser" not in caplog.text


@pytest.mark.asyncio
async def test_fetch_adapt_mirror_payload_does_not_retry_http_502(monkeypatch):
    from bot.services import adapt_subscription_proxy

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
    factory = _StubSessionFactory([_StubResp(502, b"bad gateway")])

    with patch.object(adapt_subscription_proxy.aiohttp, "ClientSession", factory):
        status, body, _ = await adapt_subscription_proxy.fetch_adapt_mirror_payload(
            "00000000-0000-0000-0000-000000000004"
        )

    assert status == 502
    assert body == b"bad gateway"
    assert len(factory.calls) == 1


@pytest.mark.asyncio
async def test_fetch_adapt_mirror_payload_does_not_fallback_direct_after_proxy_timeouts(monkeypatch):
    import asyncio
    from bot.services import adapt_subscription_proxy

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
    factory = _StubSessionFactory([asyncio.TimeoutError(), asyncio.TimeoutError()])

    with patch.object(adapt_subscription_proxy.aiohttp, "ClientSession", factory):
        with pytest.raises(asyncio.TimeoutError):
            await adapt_subscription_proxy.fetch_adapt_mirror_payload(
                "00000000-0000-0000-0000-000000000006"
            )

    assert len(factory.calls) == 2
    assert all(c[1]["proxy"] == "http://127.0.0.1:3128" for c in factory.calls)


@pytest.mark.asyncio
async def test_fetch_adapt_mirror_payload_falls_back_direct_when_proxy_unreachable(monkeypatch):
    import aiohttp
    from aiohttp.client_reqrep import ConnectionKey
    from bot.services import adapt_subscription_proxy

    _clear_proxy_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:3128")
    conn_key = ConnectionKey("127.0.0.1", 3128, False, False, None, None, None)
    err = aiohttp.ClientConnectorError(conn_key, OSError(111, "Connection refused"))
    factory = _StubSessionFactory([err, err, _StubResp(200, b"direct-ok")])

    with patch.object(adapt_subscription_proxy.aiohttp, "ClientSession", factory):
        status, body, _ = await adapt_subscription_proxy.fetch_adapt_mirror_payload(
            "00000000-0000-0000-0000-000000000005"
        )

    assert status == 200
    assert body == b"direct-ok"
    assert len(factory.calls) == 3
    assert factory.calls[0][1]["proxy"] == "http://127.0.0.1:3128"
    assert factory.calls[1][1]["proxy"] == "http://127.0.0.1:3128"
    assert "proxy" not in factory.calls[2][1]


@pytest.mark.asyncio
async def test_fetch_adapt_mirror_payload_falls_back_direct_on_proxy_http_503(monkeypatch):
    import aiohttp
    from multidict import CIMultiDict, CIMultiDictProxy
    from yarl import URL
    from bot.services import adapt_subscription_proxy

    _clear_proxy_env(monkeypatch)
    proxy_url = "http://user:pass@127.0.0.1:3128"
    monkeypatch.setenv("HTTPS_PROXY", proxy_url)
    req_info = aiohttp.RequestInfo(
        url=URL(proxy_url),
        method="GET",
        headers=CIMultiDictProxy(CIMultiDict()),
        real_url=URL(proxy_url),
    )
    err = aiohttp.ClientHttpProxyError(req_info, (), status=503, message="Service Unavailable")
    factory = _StubSessionFactory([err, err, _StubResp(200, b"direct-503-ok")])

    with patch.object(adapt_subscription_proxy.aiohttp, "ClientSession", factory):
        status, body, _ = await adapt_subscription_proxy.fetch_adapt_mirror_payload(
            "00000000-0000-0000-0000-000000000007"
        )

    assert status == 200
    assert body == b"direct-503-ok"
    assert len(factory.calls) == 3
    assert "proxy" not in factory.calls[2][1]
