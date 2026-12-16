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


# ── inject_subscription_direct_routing ────────────────────────────────────────

def test_inject_subscription_direct_routing_xray_json_list_and_idempotent():
    import json
    from bot.services.adapt_subscription_proxy import (
        _DIRECT_SUBSCRIPTION_RULE_TAG,
        inject_subscription_direct_routing,
    )

    payload = [
        {
            "outbounds": [
                {"protocol": "vless", "tag": "proxy"},
                {"protocol": "freedom", "tag": "direct"},
            ],
            "routing": {
                "domainStrategy": "IPIfNonMatch",
                "rules": [
                    {"type": "field", "inboundTag": ["primary"], "balancerTag": "primary-select"},
                    {"type": "field", "domain": ["domain:push.apple.com"], "outboundTag": "direct"},
                    {"type": "field", "network": "tcp,udp", "balancerTag": "fragment-select"},
                ],
            },
        },
        {
            "outbounds": [{"protocol": "freedom", "tag": "direct-out"}],
            "routing": {"rules": []},
        },
        {
            # No freedom outbound: must be left untouched so no dangling outboundTag is created
            "outbounds": [{"protocol": "vless", "tag": "proxy"}],
            "routing": {"rules": []},
        },
    ]
    raw = json.dumps(payload, indent=2).encode("utf-8")

    with patch("bot.services.adapt_subscription_proxy.settings") as mock_settings:
        mock_settings.adapt_subscription_base_url = "https://darimiru.xyz"
        mock_settings.subscription_base_url = "https://darimiru.ru"
        mock_settings.base_webhook_url = "https://darimiru.ru/vpnbot"
        mock_settings.public_webstore_base_url = "https://127.0.0.1:8900"
        updated = inject_subscription_direct_routing(raw, content_type="application/json")
        # Second pass must be a no-op (exact same bytes)
        assert inject_subscription_direct_routing(updated, content_type="application/json") == updated

    parsed = json.loads(updated.decode("utf-8"))
    assert parsed[0]["routing"]["rules"][0] == {
        "type": "field",
        "ruleTag": _DIRECT_SUBSCRIPTION_RULE_TAG,
        "domain": ["domain:darimiru.ru", "domain:darimiru.xyz"],
        "outboundTag": "direct",
    }
    assert parsed[1]["routing"]["rules"][0]["outboundTag"] == "direct-out"
    assert parsed[2]["routing"]["rules"] == []


def test_inject_subscription_direct_routing_ignores_plain_text_and_invalid_json():
    from bot.services.adapt_subscription_proxy import inject_subscription_direct_routing

    plain = b"vless://uuid@example.com:443#Test\n"
    assert inject_subscription_direct_routing(plain, content_type="text/plain", domains=["darimiru.xyz"]) == plain

    broken = b"[{not valid json"
    assert inject_subscription_direct_routing(broken, content_type="application/json", domains=["darimiru.xyz"]) == broken


def test_inject_subscription_direct_routing_inserts_even_if_direct_rule_is_after_balancer():
    import json
    from bot.services.adapt_subscription_proxy import inject_subscription_direct_routing

    payload = {
        "outbounds": [{"protocol": "freedom", "tag": "direct"}],
        "routing": {
            "rules": [
                {"type": "field", "inboundTag": ["primary"], "balancerTag": "primary-select"},
                {"type": "field", "domain": ["domain:darimiru.xyz"], "outboundTag": "direct"},
            ]
        },
    }
    raw = json.dumps(payload).encode("utf-8")
    updated = json.loads(inject_subscription_direct_routing(raw, domains=["darimiru.xyz"]).decode("utf-8"))
    assert updated["routing"]["rules"][0]["domain"] == ["domain:darimiru.xyz"]
    assert updated["routing"]["rules"][0]["outboundTag"] == "direct"


@pytest.mark.asyncio
async def test_fetch_adapt_mirror_payload_injects_direct_routing_and_drops_etag(monkeypatch):
    import json
    from bot.services import adapt_subscription_proxy

    _clear_proxy_env(monkeypatch)
    upstream_json = json.dumps([
        {
            "outbounds": [{"protocol": "freedom", "tag": "direct"}],
            "routing": {"rules": []},
        }
    ]).encode("utf-8")
    resp = _StubResp(
        200,
        upstream_json,
        headers={"Content-Type": "application/json; charset=utf-8", "ETag": '"v1"'},
    )
    factory = _StubSessionFactory([resp])

    with (
        patch.object(adapt_subscription_proxy.aiohttp, "ClientSession", factory),
        patch.object(adapt_subscription_proxy, "settings") as mock_settings,
    ):
        mock_settings.adapt_subscription_base_url = "https://darimiru.xyz"
        mock_settings.subscription_base_url = "https://darimiru.ru"
        mock_settings.base_webhook_url = ""
        mock_settings.public_webstore_base_url = ""
        mock_settings.subscription_profile_title = ""
        mock_settings.subscription_support_url = ""
        mock_settings.subscription_profile_web_page_url = ""
        mock_settings.subscription_announce = ""
        mock_settings.subscription_announce_url = ""
        status, body, headers = await adapt_subscription_proxy.fetch_adapt_mirror_payload(
            "00000000-0000-0000-0000-000000000008"
        )

    assert status == 200
    assert "etag" not in headers
    assert headers["cache-control"] == "no-cache"
    parsed = json.loads(body.decode("utf-8"))
    assert parsed[0]["routing"]["rules"][0]["domain"] == ["domain:darimiru.ru", "domain:darimiru.xyz"]
