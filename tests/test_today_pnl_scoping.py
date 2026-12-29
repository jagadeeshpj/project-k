"""Unit tests ensuring Today's P&L scopes realized totals to the current IST trading day."""

from pathlib import Path

from backend import core


def _insert_order(
    store: core.Store,
    *,
    symbol: str,
    side: str,
    quantity: int,
    price: float,
    fee_paise: int,
    realized_paise: int,
    status: str,
    trading_day: str,
    created_at: str,
) -> None:
    with store.connect() as conn:
        conn.execute(
            """INSERT INTO orders
               (symbol, side, quantity, price, price_paise, fee, fee_paise, realized_paise, status, trading_day, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                symbol,
                side,
                quantity,
                price,
                round(price * 100),
                fee_paise / 100,
                fee_paise,
                realized_paise,
                status,
                trading_day,
                created_at,
            ),
        )
        conn.commit()


def test_snapshot_scopes_today_realized_pnl_and_fees(tmp_path: Path, monkeypatch) -> None:
    store = core.Store(str(tmp_path / "test_pnl.db"))
    monkeypatch.setattr(core, "day_key", lambda now=None: "2026-12-29")

    # Prior-day filled order: -1198 paise realized, 198 paise fee
    _insert_order(
        store,
        symbol="INFY",
        side="SELL",
        quantity=1,
        price=1850.0,
        fee_paise=198,
        realized_paise=-1198,
        status="FILLED",
        trading_day="2026-12-28",
        created_at="2026-12-28T10:15:00+05:30",
    )
    # Today filled order: -260 paise realized, 60 paise fee
    _insert_order(
        store,
        symbol="TCS",
        side="SELL",
        quantity=1,
        price=4125.0,
        fee_paise=60,
        realized_paise=-260,
        status="FILLED",
        trading_day="2026-12-29",
        created_at="2026-12-29T10:15:00+05:30",
    )
    # Today non-FILLED order must be excluded from all totals
    _insert_order(
        store,
        symbol="RELIANCE",
        side="SELL",
        quantity=1,
        price=2980.0,
        fee_paise=50,
        realized_paise=-500,
        status="REJECTED",
        trading_day="2026-12-29",
        created_at="2026-12-29T10:20:00+05:30",
    )

    snap = core.snapshot(store)

    # All-time totals stay backward-compatible (include prior-day + today FILLED)
    assert snap["realized_net_paise"] == -1458
    assert snap["total_fees_paise"] == 258
    assert snap["realized_before_charges_paise"] == -1458 + 258

    # Today-scoped totals exclude prior-day fills and non-FILLED orders
    assert snap["today_realized_net_paise"] == -260
    assert snap["today_fees_paise"] == 60


def test_snapshot_today_pnl_zero_when_only_prior_day_fills_exist(tmp_path: Path, monkeypatch) -> None:
    store = core.Store(str(tmp_path / "test_pnl_empty_today.db"))
    monkeypatch.setattr(core, "day_key", lambda now=None: "2026-12-29")

    _insert_order(
        store,
        symbol="INFY",
        side="SELL",
        quantity=1,
        price=1850.0,
        fee_paise=198,
        realized_paise=-1198,
        status="FILLED",
        trading_day="2026-12-28",
        created_at="2026-12-28T10:15:00+05:30",
    )

    snap = core.snapshot(store)

    assert snap["realized_net_paise"] == -1198
    assert snap["total_fees_paise"] == 198
    assert snap["today_realized_net_paise"] == 0
    assert snap["today_fees_paise"] == 0


def test_home_js_uses_today_realized_net_paise() -> None:
    home_js = (Path(__file__).resolve().parent.parent / "backend" / "static" / "ws" / "home.js").read_text(encoding="utf-8")
    assert "dash.today_realized_net_paise ?? dash.realized_net_paise" in home_js
    assert '"Today\'s P&L"' in home_js
