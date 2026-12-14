"""MR-05: provider token ceilings use the same IST day key as the AI request rows."""
from datetime import datetime
from types import SimpleNamespace

import pytest

from backend import lifecycle
from backend.ai_providers import ProviderError, Providers
from backend.core import Store

IST = lifecycle.IST
CONFIG = SimpleNamespace(daily_tokens=100, monthly_tokens=1000)


def at(monkeypatch, hour, minute, day):
    stamp = datetime(2026, 12, day, hour, minute, tzinfo=IST).timestamp()
    monkeypatch.setattr(lifecycle, "time", lambda: stamp)


@pytest.fixture
def store(tmp_path):
    return Store(str(tmp_path / "paper.db"))


def test_ceiling_rolls_over_at_ist_midnight(store, monkeypatch):
    providers = Providers(None)
    at(monkeypatch, 23, 59, 14)  # 18:29 UTC, same UTC date
    providers.reserve(store, "p", CONFIG, 90)
    assert providers.usage(store, "p")["daily_tokens"] == 90
    with pytest.raises(ProviderError):
        providers.reserve(store, "p", CONFIG, 20)
    at(monkeypatch, 0, 1, 15)  # 18:31 UTC, still the previous UTC date
    assert providers.usage(store, "p") == {"daily_tokens": 0, "monthly_tokens": 90, "estimated_monthly_usd": 0}
    providers.reserve(store, "p", CONFIG, 90)  # a new IST day has a fresh daily ceiling
    with store.connect() as conn:
        days = [row[0] for row in conn.execute("SELECT day FROM ai_usage ORDER BY id")]
    assert days == ["2026-12-14", "2026-12-15"]


def test_month_follows_ist_date(store, monkeypatch):
    providers = Providers(None)
    stamp = datetime(2027, 1, 1, 0, 1, tzinfo=IST).timestamp()  # 2026-12-31 18:31 UTC
    monkeypatch.setattr(lifecycle, "time", lambda: stamp)
    providers.reserve(store, "p", CONFIG, 10)
    with store.connect() as conn:
        assert conn.execute("SELECT day FROM ai_usage").fetchone()[0] == "2027-01-01"
    assert providers.usage(store, "p")["monthly_tokens"] == 10
