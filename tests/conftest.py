from pathlib import Path
from tempfile import TemporaryDirectory

import pytest


def pytest_sessionstart(session):
    # Test modules import the application during collection, before fixture setup.
    directory = TemporaryDirectory(prefix="nexus-pytest-")
    environment = pytest.MonkeyPatch()
    session.config.add_cleanup(directory.cleanup)
    session.config.add_cleanup(environment.undo)
    environment.setenv("NEXUS_DATABASE_PATH", str(Path(directory.name) / "bootstrap.db"))
    environment.setenv("LOCALAPPDATA", directory.name)


@pytest.fixture(autouse=True)
def flat_daily_loss_marks(monkeypatch):
    """No market feed in tests: every holding is marked at its day basis (no unrealized move). test_daily_loss opts out."""
    from backend import daily_loss
    from backend.lifecycle import round_div

    def flat(conn, ledger, now):
        parts = daily_loss.daily_pnl(conn, ledger, now)["components"]
        return {p["symbol"]: round_div(p["day_basis_value_paise"], p["quantity"]) for p in parts if p["quantity"]}, []
    monkeypatch.setattr(daily_loss, "marks_for_holdings", flat)
