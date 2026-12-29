from datetime import datetime

import pytest
from pydantic import ValidationError

from backend.lifecycle import IST
from backend.shortlist_config import ShortlistSettings, Window, current_window, quotas, should_run, load_settings, save_settings
from backend.core import Store
from backend.shortlist_types import HORIZONS


def ts(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=IST).timestamp()


def test_defaults_match_spec():
    s = ShortlistSettings()
    assert (s.pool_size, s.detail_size, s.ai_size, s.market_ai_per_cycle, s.ai_daily_calls) == (200, 50, 20, 10, 150)


def test_size_order_validated():
    with pytest.raises(ValidationError):
        ShortlistSettings(pool_size=40, detail_size=50)


def test_quota_missing_horizon_rejected():
    with pytest.raises(ValidationError):
        ShortlistSettings(horizon_quota={"intraday": 1.0})


def test_quotas_respect_totals():
    s = ShortlistSettings()
    for w in ("pre_market", "market", "after_market", "overnight", "weekend_holiday"):
        q = quotas(s, w)
        assert sum(v["pool"] for v in q.values()) <= 200 and sum(v["ai"] for v in q.values()) <= 20
        for h in HORIZONS:
            if w == "weekend_holiday" and s.weekend_quota[h] <= 0:
                assert q[h] == {"pool": 0, "detail": 0, "ai": 0}
            else:
                assert all(q[h][k] >= 1 for k in ("pool", "detail", "ai"))


def test_overnight_workload_runs_stage1_without_broad_fetch():
    from backend.shortlist_config import _WORKLOAD
    assert {"positions", "stage1", "stage3"}.issubset(_WORKLOAD["overnight"])
    assert "stage4" not in _WORKLOAD["overnight"]
    assert "broad_fetch" not in _WORKLOAD["overnight"]


def test_window_ist_boundaries_and_fallback():
    s = ShortlistSettings()
    assert datetime(2026, 12, 10, 22, 30).replace(tzinfo=__import__("datetime").timezone.utc).timestamp() == ts(2026, 12, 11, 4, 0)
    assert current_window(ts(2026, 12, 11, 4, 0), s, trading_day=True).name == "overnight"
    assert current_window(ts(2026, 12, 11, 9, 15), s, trading_day=True).name == "market"
    assert current_window(ts(2026, 12, 11, 15, 31), s, trading_day=True).name != "market"
    assert current_window(ts(2026, 12, 11, 11, 0), s, trading_day=False).name == "weekend_holiday"
    sat = current_window(ts(2026, 12, 12, 11, 0), s, trading_day=None)
    assert sat.name == "weekend_holiday" and sat.source == "weekday_fallback"
    assert current_window(ts(2026, 12, 11, 11, 0), s, trading_day=None).name == "market"


def test_should_run():
    s = ShortlistSettings(continuous=False, windows={"market": Window(start="09:15", end="15:30")})
    night = current_window(ts(2026, 12, 11, 22, 0), s, trading_day=True)
    assert not should_run(s, night, emergency_stop=False, woken=False).run
    assert should_run(s, night, emergency_stop=False, woken=True).run
    mkt = current_window(ts(2026, 12, 11, 10, 0), s, trading_day=True)
    d = should_run(s, mkt, emergency_stop=True, woken=False)
    assert d.run and "positions" in d.workload and not d.workload & {"stage3", "stage4", "broad_fetch"}


def test_settings_roundtrip(tmp_path):
    st = Store(tmp_path / "s.db")
    assert load_settings(st) == ShortlistSettings()
    save_settings(st, ShortlistSettings(pool_size=300))
    assert load_settings(st).pool_size == 300


def test_read_share_session_capped_at_quarter():
    import pytest
    from backend.shortlist_config import ShortlistSettings
    with pytest.raises(ValueError):
        ShortlistSettings(read_share_session=0.3)
