"""Tests for Upstox authentication diagnosis and minimal safe fixes."""

from __future__ import annotations

import base64
import json
import os
from time import time

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend import paper_execution as pe
from backend.core import Store, verify_audit_chain
from backend.lifecycle import reconcile
from backend.real_broker import place_order
from backend.trading_mode import RealTradingLocked
from backend.upstox import (
    API,
    INDEX_KEYS,
    MarketError,
    MarketSettings,
    UpstoxMarket,
    jwt_expiry_claims,
    load_settings,
    request_bytes,
)
from backend.upstox_routes import upstox_router
from backend.upstox_secret import WindowsTokenStore


def _make_jwt(*, iat: int, exp: int, iss: str = "udapi-gateway-service") -> str:
    hdr = base64.urlsafe_b64encode(json.dumps({"alg": "HS256", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    pay = base64.urlsafe_b64encode(json.dumps({"iat": iat, "exp": exp, "iss": iss, "sub": "redacted"}).encode()).rstrip(b"=").decode()
    return f"{hdr}.{pay}.fake-signature-for-unit-test"


class _MemVault:
    def __init__(self, tmp_path, token: str | None = None):
        self.path = tmp_path / "vault.dpapi"
        self._token = token
        if token is not None:
            self.path.write_bytes(b"opaque")

    def save(self, token: str):
        self._token = token
        self.path.write_bytes(b"opaque")

    def load(self) -> str | None:
        return self._token


def test_jwt_expiry_claims_only_returns_safe_timestamps():
    now = int(time())
    tok = _make_jwt(iat=now - 60, exp=now + 3600)
    claims = jwt_expiry_claims(tok)
    assert claims == {"iat": now - 60, "exp": now + 3600}
    assert "sub" not in claims and "iss" not in claims
    assert jwt_expiry_claims("not-a-jwt") == {}


@pytest.mark.parametrize("auth_type", ["oauth", "analytics"])
def test_valid_jwt_passes_rest_quotes_and_ws_authorize_without_switching_type(tmp_path, auth_type):
    now = int(time())
    tok = _make_jwt(iat=now - 60, exp=now + 3600)
    seen = []

    def fetch(url, params=None, token=None):
        assert token == tok
        seen.append(url)
        if "/authorize" in url:
            return json.dumps({"status": "success", "data": {"authorized_redirect_uri": "wss://ws.upstox.com/v3/feed"}}).encode()
        return json.dumps({"status": "success", "data": {"NSE_INDEX|Nifty 50": {"last_price": 24000.0}}}).encode()

    cfg = MarketSettings(enabled=True, auth_type=auth_type)
    mkt = UpstoxMarket(token_store=_MemVault(tmp_path, tok), fetch=fetch)
    assert mkt.token(cfg) == tok
    assert mkt.test_connection(cfg)["ok"] is True
    assert mkt.authorize_socket(cfg) == "wss://ws.upstox.com/v3/feed"
    assert mkt.status(cfg)["auth_type"] == auth_type  # never silently switched
    assert any(u.endswith("/v3/market-quote/ltp") for u in seen)
    assert any(u.endswith("/v3/feed/market-data-feed/authorize") for u in seen)


def test_expired_jwt_fails_fast_locally_with_zero_http_calls(tmp_path):
    now = int(time())
    expired = _make_jwt(iat=now - 10_000, exp=now - 3600)
    calls = []

    def fetch(url, params=None, token=None):
        calls.append(url)
        raise AssertionError("Must not issue HTTP request with expired JWT")

    cfg = MarketSettings(enabled=True, auth_type="oauth", expires=None)
    mkt = UpstoxMarket(token_store=_MemVault(tmp_path, expired), fetch=fetch)
    with pytest.raises(MarketError) as exc:
        mkt.get(cfg, "/v3/market-quote/quotes", {"instrument_key": INDEX_KEYS["NIFTY 50"]})
    assert exc.value.status == 401 and "expired" in str(exc.value).lower()
    assert calls == []
    st = mkt.status(cfg)
    assert st["token_status"] == "EXPIRED" and st["remaining_seconds"] == 0


def test_put_settings_rejects_expired_jwt_without_overwriting_or_echoing(tmp_path):
    now = int(time())
    existing = _make_jwt(iat=now - 60, exp=now + 7200)
    expired = _make_jwt(iat=now - 10_000, exp=now - 300)
    vault = _MemVault(tmp_path, existing)
    store = Store(str(tmp_path / "upstox_auth.db"))
    mkt = UpstoxMarket(token_store=vault)

    async def noop(_v):
        return None
    mkt.change_connection = noop

    app = FastAPI()
    app.include_router(upstox_router(mkt, lambda: store))
    client = TestClient(app, base_url="http://127.0.0.1")

    res = client.put("/api/upstox/settings", json={"auth_type": "oauth", "token": expired})
    assert res.status_code == 422
    assert "expired" in res.json()["detail"].lower()
    assert expired not in res.text
    assert vault.load() == existing  # original credential preserved


def test_request_bytes_extracts_sanitized_udapi_error_code(monkeypatch):
    monkeypatch.delenv("NEXUS_MARKET_MODE", raising=False)
    secret = "secret-bearer-token-should-not-appear"

    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            401,
            json={"status": "error", "errors": [{"errorCode": "UDAPI100050", "message": f"Invalid token {secret}"}]},
        )

    transport = httpx2.Client(transport=httpx2.MockTransport(handler))
    with pytest.raises(MarketError) as exc:
        request_bytes(API + "/v3/market-quote/quotes", {"instrument_key": INDEX_KEYS["NIFTY 50"]}, secret, transport=transport)
    assert exc.value.status == 401
    assert "(UDAPI100050)" in str(exc.value)
    assert secret not in str(exc.value)


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_dpapi_restart_recovery_and_paper_execution_tuple_metadata(tmp_path):
    now = int(time())
    valid = _make_jwt(iat=now - 60, exp=now + 3600)
    expired = _make_jwt(iat=now - 10_000, exp=now - 100)
    dpapi_path = tmp_path / "market.dpapi"
    vault1 = WindowsTokenStore(dpapi_path)
    vault1.save(valid)

    # Simulate restart with fresh UpstoxMarket instance
    mkt = UpstoxMarket(token_store=WindowsTokenStore(dpapi_path))
    cfg = MarketSettings(enabled=True, auth_type="oauth")
    assert mkt.token(cfg) == valid
    # token_metadata() caches a 2-tuple (mtime, claims); verify paper_execution._market_quote handles it safely
    mkt.token_metadata()
    assert isinstance(mkt.credential_metadata, tuple)
    mkt.connection = "CONNECTED"
    tick, _, auth_err, _ = pe._market_quote(mkt, "INFY", fixture=False, now=now)
    assert auth_err is None

    # Expired tuple metadata must fail closed cleanly (no AttributeError)
    mkt.credential_metadata = (123, {"iat": now - 10_000, "exp": now - 100})
    _, _, auth_err2, _ = pe._market_quote(mkt, "INFY", fixture=False, now=now)
    assert auth_err2 is not None and "expired" in auth_err2.lower()

    # Safety invariants: DPAPI expired token does not touch ledger or live execution lock
    store = Store(str(tmp_path / "ledger.db"))
    with store.connect() as conn:
        assert reconcile(conn)["unresolved"] == 0
        assert verify_audit_chain(conn, store.checkpoint_dir)["ok"] is True
    with pytest.raises(RealTradingLocked):
        place_order("INFY", "BUY", 1, 100.0)
