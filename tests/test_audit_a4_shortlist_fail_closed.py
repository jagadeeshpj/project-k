import logging

from backend.core import Store
from backend.shortlist_config import KEY, load_settings


def _assert_fail_closed(settings):
    assert settings.enabled is False
    assert settings.continuous is False
    assert settings.on_demand is False
    assert settings.scheduled is False
    assert settings.ai_daily_calls == 0


def test_missing_row_returns_defaults(tmp_path, caplog):
    store = Store(tmp_path / "missing.db")
    with caplog.at_level(logging.WARNING, logger="backend.shortlist_config"):
        settings = load_settings(store)
    assert settings.enabled is True
    assert settings.ai_daily_calls == 150
    assert not caplog.records


def test_corrupt_json_fails_closed_and_warns(tmp_path, caplog):
    store = Store(tmp_path / "corrupt.db")
    store.set_setting(KEY, "{not valid json")
    with caplog.at_level(logging.WARNING, logger="backend.shortlist_config"):
        settings = load_settings(store)
    _assert_fail_closed(settings)
    assert any(r.levelno >= logging.WARNING and KEY in r.getMessage() for r in caplog.records)
    with store.connect() as conn:
        event = conn.execute(
            "SELECT type, category, severity FROM workstation_events WHERE type='SHORTLIST_SETTINGS_INVALID'"
        ).fetchone()
    assert event is not None
    assert (event["category"], event["severity"]) == ("system", 2)


def test_schema_invalid_json_fails_closed_and_warns(tmp_path, caplog):
    store = Store(tmp_path / "invalid.db")
    store.set_setting(KEY, '{"ai_daily_calls": -5}')
    with caplog.at_level(logging.WARNING, logger="backend.shortlist_config"):
        settings = load_settings(store)
    _assert_fail_closed(settings)
    assert any(r.levelno >= logging.WARNING and KEY in r.getMessage() for r in caplog.records)
    with store.connect() as conn:
        event = conn.execute(
            "SELECT type, category, severity FROM workstation_events WHERE type='SHORTLIST_SETTINGS_INVALID'"
        ).fetchone()
    assert event is not None
    assert (event["category"], event["severity"]) == ("system", 2)


def test_publish_warning_failure_does_not_crash_load_settings(tmp_path, monkeypatch, caplog):
    from backend import activity

    def boom(*args, **kwargs):
        raise RuntimeError("event sink down")

    monkeypatch.setattr(activity, "publish", boom)
    store = Store(tmp_path / "sink_down.db")
    store.set_setting(KEY, "corrupt")
    with caplog.at_level(logging.WARNING, logger="backend.shortlist_config"):
        settings = load_settings(store)
    _assert_fail_closed(settings)
    assert any(r.levelno >= logging.WARNING and KEY in r.getMessage() for r in caplog.records)
