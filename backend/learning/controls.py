"""P5 cautionary auto-controls and drift monitors for the autonomous learning loop.

Safety invariant: auto-controls are strictly asymmetric. They may ONLY tighten
or restrict behavior (cooldown, downgrade PAPER_AUTHORIZED -> MONITOR, or cap
regime size multiplier in (0.0, 1.0]). Any attempt to apply a forbidden or
loosening action fails closed with PermissionError and an audit record.
Auto-controls NEVER mutate live settings.strategy_book.
"""

from __future__ import annotations

import json
import math
import sqlite3
import time
from typing import Any

from backend.learning.config import load_learning_settings

CONTROL_TYPES: tuple[str, ...] = (
    "COOLDOWN",
    "DOWNGRADE_TO_MONITOR",
    "REGIME_SIZE_CAP",
)

MONITOR_TYPES: tuple[str, ...] = (
    "INDICATOR_DIST",
    "FEED_QUALITY",
    "STRATEGY_PERF",
    "AI_CALIBRATION",
    "PROVIDER_QUALITY",
    "MODEL_VERSION",
)

FORBIDDEN_AUTO_ACTIONS: frozenset[str] = frozenset(
    {
        "UPGRADE_TO_PAPER_AUTHORIZED",
        "RAISE_RISK_LIMIT",
        "WIDEN_STOP",
        "LOWER_MIN_SCORE",
        "BYPASS_GATE",
        "DISABLE_EMERGENCY_STOP",
        "LOOSEN_RULE",
        "AUTO_APPROVE",
    }
)


def _now_ts(now: int | None) -> int:
    return int(time.time()) if now is None else int(now)


def _row_to_control_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    raw = data.get("trigger_metric_json")
    data["trigger_metric"] = json.loads(raw) if raw else None
    data["active"] = bool(data["active"])
    return data


def _row_to_alert_dict(row: sqlite3.Row) -> dict[str, Any]:
    data = dict(row)
    data["metrics"] = json.loads(data["metrics_json"])
    return data


def _audit_forbidden(
    store,
    detail: dict[str, Any],
    *,
    conn: sqlite3.Connection | None,
    actor: str = "auto_control",
) -> None:
    if conn is not None:
        store.audit("learning_forbidden_action_blocked", detail, conn, actor=actor)
    else:
        store.audit("learning_forbidden_action_blocked", detail, actor=actor)


def _validate_multiplier(multiplier: Any) -> tuple[bool, float | None, str]:
    if multiplier is None or isinstance(multiplier, bool):
        return False, None, "REGIME_SIZE_CAP requires a numeric multiplier in (0.0, 1.0]"
    try:
        value = float(multiplier)
    except (TypeError, ValueError):
        return False, None, f"REGIME_SIZE_CAP multiplier is not numeric: {multiplier!r}"
    if not math.isfinite(value):
        return False, None, f"REGIME_SIZE_CAP multiplier must be finite: {multiplier!r}"
    if value <= 0.0 or value > 1.0:
        return (
            False,
            None,
            f"REGIME_SIZE_CAP multiplier must be strictly in (0.0, 1.0], got {value}",
        )
    return True, value, ""


def _apply_control_in_conn(
    store,
    conn: sqlite3.Connection,
    *,
    control_type: str,
    scope_key: str,
    reason: str,
    strategy_id: str | None = None,
    regime: str | None = None,
    multiplier: float | None = None,
    trigger_metric: dict[str, Any] | None = None,
    expiry_seconds: int | None = None,
    now: int | None = None,
    validated_multiplier: float | None = None,
) -> dict[str, Any]:
    ts = _now_ts(now)
    settings = load_learning_settings(conn)

    if expiry_seconds is None:
        if control_type == "COOLDOWN":
            ttl = int(settings.cooldown_hours) * 3600
        else:
            ttl = int(settings.control_expiry_days) * 86400
    else:
        ttl = int(expiry_seconds)
    if ttl <= 0:
        raise ValueError(f"expiry_seconds must be positive, got {expiry_seconds!r}")
    expires_at = ts + ttl

    downgraded_version: str | None = None
    if control_type == "DOWNGRADE_TO_MONITOR" and strategy_id:
        active_row = conn.execute(
            """SELECT id, version FROM learning_strategy_versions
               WHERE strategy_id=? AND status='PAPER_AUTHORIZED'
               ORDER BY id DESC LIMIT 1""",
            (strategy_id,),
        ).fetchone()
        if active_row is not None:
            conn.execute(
                """UPDATE learning_strategy_versions
                   SET status='MONITOR'
                   WHERE id=? AND status='PAPER_AUTHORIZED'""",
                (active_row["id"],),
            )
            downgraded_version = str(active_row["version"])

    metric_json = json.dumps(trigger_metric, sort_keys=True) if trigger_metric is not None else None
    cur = conn.execute(
        """INSERT INTO learning_controls (
            control_type, scope_key, strategy_id, regime, multiplier,
            reason, trigger_metric_json, active, created_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)""",
        (
            control_type,
            scope_key,
            strategy_id,
            regime,
            validated_multiplier,
            reason,
            metric_json,
            ts,
            expires_at,
        ),
    )
    row = conn.execute(
        "SELECT * FROM learning_controls WHERE id=?",
        (cur.lastrowid,),
    ).fetchone()
    record = _row_to_control_dict(row)
    if downgraded_version is not None:
        record["downgraded_version"] = downgraded_version

    store.audit(
        "learning_control_applied",
        {
            "control_id": record["id"],
            "control_type": control_type,
            "scope_key": scope_key,
            "strategy_id": strategy_id,
            "regime": regime,
            "multiplier": validated_multiplier,
            "reason": reason,
            "trigger_metric": trigger_metric,
            "downgraded_version": downgraded_version,
            "expires_at": expires_at,
        },
        conn,
        actor="auto_control",
    )
    return record


def apply_control(
    store,
    *,
    control_type: str,
    scope_key: str,
    reason: str,
    strategy_id: str | None = None,
    regime: str | None = None,
    multiplier: float | None = None,
    trigger_metric: dict[str, Any] | None = None,
    expiry_seconds: int | None = None,
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Apply a cautionary auto-control with strict asymmetry enforcement."""
    if control_type in FORBIDDEN_AUTO_ACTIONS or control_type not in CONTROL_TYPES:
        detail = {
            "action": control_type,
            "scope_key": scope_key,
            "strategy_id": strategy_id,
            "regime": regime,
            "multiplier": multiplier,
            "reason": reason,
            "error": "Forbidden or unsupported auto-control action",
        }
        _audit_forbidden(store, detail, conn=conn)
        raise PermissionError(f"Forbidden or unsupported auto-control action: {control_type!r}")

    validated_multiplier: float | None = None
    if control_type == "REGIME_SIZE_CAP":
        ok, validated_multiplier, err = _validate_multiplier(multiplier)
        if not ok:
            detail = {
                "action": control_type,
                "scope_key": scope_key,
                "strategy_id": strategy_id,
                "regime": regime,
                "multiplier": multiplier,
                "reason": reason,
                "error": err,
            }
            _audit_forbidden(store, detail, conn=conn)
            raise PermissionError(err)

    if expiry_seconds is not None and int(expiry_seconds) <= 0:
        raise ValueError(f"expiry_seconds must be positive, got {expiry_seconds!r}")

    kwargs = dict(
        control_type=control_type,
        scope_key=scope_key,
        reason=reason,
        strategy_id=strategy_id,
        regime=regime,
        multiplier=multiplier,
        trigger_metric=trigger_metric,
        expiry_seconds=expiry_seconds,
        now=now,
        validated_multiplier=validated_multiplier,
    )
    if conn is not None:
        return _apply_control_in_conn(store, conn, **kwargs)
    with store.connect() as c:
        return _apply_control_in_conn(store, c, **kwargs)


def _disable_control_in_conn(
    store,
    conn: sqlite3.Connection,
    control_id: int,
    *,
    actor: str = "operator",
    reason: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM learning_controls WHERE id=?",
        (control_id,),
    ).fetchone()
    if row is None:
        raise ValueError(f"Control id={control_id} not found")
    ts = _now_ts(now)
    conn.execute(
        """UPDATE learning_controls
           SET active=0, disabled_at=?, disabled_by=?, disable_reason=?
           WHERE id=?""",
        (ts, actor, reason, control_id),
    )
    updated = conn.execute(
        "SELECT * FROM learning_controls WHERE id=?",
        (control_id,),
    ).fetchone()
    record = _row_to_control_dict(updated)
    note = (
        "Control disabled. Strategy authorization is NOT auto-upgraded; "
        "owner must re-authorize separately if desired."
    )
    record["note"] = note
    store.audit(
        "learning_control_disabled",
        {
            "control_id": control_id,
            "control_type": record["control_type"],
            "scope_key": record["scope_key"],
            "strategy_id": record["strategy_id"],
            "reason": reason,
            "note": note,
            "disabled_at": ts,
        },
        conn,
        actor=actor,
    )
    return record


def disable_control(
    store,
    control_id: int,
    *,
    actor: str = "operator",
    reason: str = "",
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """One-click audited disable of a control. Never auto-upgrades strategy authorization."""
    if conn is not None:
        return _disable_control_in_conn(store, conn, control_id, actor=actor, reason=reason, now=now)
    with store.connect() as c:
        return _disable_control_in_conn(store, c, control_id, actor=actor, reason=reason, now=now)


def _expire_stale_in_conn(
    store,
    conn: sqlite3.Connection,
    *,
    now: int | None = None,
) -> int:
    ts = _now_ts(now)
    rows = conn.execute(
        "SELECT id, control_type, scope_key, strategy_id, expires_at FROM learning_controls WHERE active=1 AND expires_at<=?",
        (ts,),
    ).fetchall()
    if not rows:
        return 0
    ids = [int(r["id"]) for r in rows]
    placeholders = ",".join("?" for _ in ids)
    conn.execute(
        f"UPDATE learning_controls SET active=0 WHERE id IN ({placeholders}) AND active=1",
        ids,
    )
    for r in rows:
        store.audit(
            "learning_control_expired",
            {
                "control_id": int(r["id"]),
                "control_type": r["control_type"],
                "scope_key": r["scope_key"],
                "strategy_id": r["strategy_id"],
                "expires_at": int(r["expires_at"]),
                "expired_at": ts,
            },
            conn,
            actor="system",
        )
    return len(ids)


def expire_stale_controls(
    store,
    *,
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> int:
    """Deactivate all active controls whose expires_at <= now and audit each expiry."""
    if conn is not None:
        return _expire_stale_in_conn(store, conn, now=now)
    with store.connect() as c:
        return _expire_stale_in_conn(store, c, now=now)


def effective_regime_multiplier(
    conn: sqlite3.Connection,
    regime: str,
    *,
    now: int | None = None,
) -> float:
    """Return the strictest active non-expired REGIME_SIZE_CAP multiplier, capped at 1.0."""
    ts = _now_ts(now)
    row = conn.execute(
        """SELECT MIN(multiplier) AS min_mult FROM learning_controls
           WHERE control_type='REGIME_SIZE_CAP'
             AND regime=?
             AND active=1
             AND expires_at>?
             AND multiplier IS NOT NULL""",
        (regime, ts),
    ).fetchone()
    if row is None or row["min_mult"] is None:
        return 1.0
    mult = float(row["min_mult"])
    if not math.isfinite(mult) or mult <= 0.0:
        return 1.0
    return min(mult, 1.0)


def is_in_cooldown(
    conn: sqlite3.Connection,
    scope_key: str,
    *,
    now: int | None = None,
) -> dict[str, Any] | None:
    """Return the active non-expired COOLDOWN control dict for scope_key, or None."""
    ts = _now_ts(now)
    row = conn.execute(
        """SELECT * FROM learning_controls
           WHERE control_type='COOLDOWN'
             AND scope_key=?
             AND active=1
             AND expires_at>?
           ORDER BY expires_at DESC, id DESC LIMIT 1""",
        (scope_key, ts),
    ).fetchone()
    if row is None:
        return None
    return _row_to_control_dict(row)


def list_controls(
    conn: sqlite3.Connection,
    *,
    active_only: bool = False,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List recorded controls ordered newest first."""
    if active_only:
        rows = conn.execute(
            "SELECT * FROM learning_controls WHERE active=1 ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM learning_controls ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [_row_to_control_dict(r) for r in rows]


def list_drift_alerts(
    conn: sqlite3.Connection,
    *,
    monitor_type: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List drift alerts ordered newest first, optionally filtered by monitor_type."""
    if monitor_type is not None:
        rows = conn.execute(
            "SELECT * FROM learning_drift_alerts WHERE monitor_type=? ORDER BY id DESC LIMIT ?",
            (monitor_type, int(limit)),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM learning_drift_alerts ORDER BY id DESC LIMIT ?",
            (int(limit),),
        ).fetchall()
    return [_row_to_alert_dict(r) for r in rows]


def _evaluate_monitor(
    monitor_type: str,
    metrics: dict[str, Any],
    *,
    downgrade_lcb_floor_r: float,
    max_drawdown_pct: float,
    strategy_id: str | None,
) -> tuple[bool, str, str, bool]:
    """Return (alerted, severity, summary, should_downgrade)."""
    if monitor_type == "INDICATOR_DIST":
        psi = float(metrics.get("psi", 0.0) or 0.0)
        z_shift = float(metrics.get("z_shift", 0.0) or 0.0)
        if psi >= 0.2 or z_shift >= 2.5:
            return (
                True,
                "WARN",
                f"Indicator distribution drift: psi={psi:.3f}, z_shift={z_shift:.2f}",
                False,
            )
        return False, "OK", "Indicator distribution within thresholds", False

    if monitor_type == "FEED_QUALITY":
        stale_ratio = float(metrics.get("stale_ratio", 0.0) or 0.0)
        missing_ratio = float(metrics.get("missing_ratio", 0.0) or 0.0)
        if stale_ratio >= 0.2 or missing_ratio >= 0.15:
            return (
                True,
                "HIGH",
                f"Feed quality degradation: stale_ratio={stale_ratio:.3f}, missing_ratio={missing_ratio:.3f}",
                bool(strategy_id),
            )
        return False, "OK", "Feed quality within thresholds", False

    if monitor_type == "STRATEGY_PERF":
        lcb_r = metrics.get("lcb_r")
        drawdown_pct = metrics.get("drawdown_pct")
        reasons: list[str] = []
        if lcb_r is not None and float(lcb_r) < downgrade_lcb_floor_r:
            reasons.append(f"lcb_r={float(lcb_r):.3f} < floor={downgrade_lcb_floor_r:.3f}")
        if drawdown_pct is not None and float(drawdown_pct) > max_drawdown_pct:
            reasons.append(f"drawdown_pct={float(drawdown_pct):.2f} > max={max_drawdown_pct:.2f}")
        if reasons:
            return (
                True,
                "HIGH",
                f"Strategy performance breach: {', '.join(reasons)}",
                True,
            )
        return False, "OK", "Strategy performance within thresholds", False

    if monitor_type == "AI_CALIBRATION":
        brier_delta = float(metrics.get("brier_delta", 0.0) or 0.0)
        brier_score = float(metrics.get("brier_score", 0.0) or 0.0)
        if brier_delta >= 0.05 or brier_score >= 0.30:
            return (
                True,
                "WARN",
                f"AI calibration drift: brier_delta={brier_delta:.3f}, brier_score={brier_score:.3f}",
                False,
            )
        return False, "OK", "AI calibration within thresholds", False

    if monitor_type == "PROVIDER_QUALITY":
        error_rate = float(metrics.get("error_rate", 0.0) or 0.0)
        invalid_schema_rate = float(metrics.get("invalid_schema_rate", 0.0) or 0.0)
        if error_rate >= 0.25 or invalid_schema_rate >= 0.15:
            return (
                True,
                "WARN",
                f"Provider quality degradation: error_rate={error_rate:.3f}, invalid_schema_rate={invalid_schema_rate:.3f}",
                False,
            )
        return False, "OK", "Provider quality within thresholds", False

    if monitor_type == "MODEL_VERSION":
        prev_ver = str(metrics.get("previous_version") or "").strip()
        curr_ver = str(metrics.get("current_version") or "").strip()
        if prev_ver and curr_ver and prev_ver != curr_ver:
            return (
                True,
                "HIGH",
                f"Model version changed: {prev_ver} -> {curr_ver}",
                True,
            )
        return False, "OK", "Model version unchanged", False

    raise ValueError(f"Unsupported monitor_type: {monitor_type!r}")


def _run_drift_monitor_in_conn(
    store,
    conn: sqlite3.Connection,
    monitor_type: str,
    metrics: dict[str, Any],
    *,
    strategy_id: str | None = None,
    regime: str | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    if monitor_type not in MONITOR_TYPES:
        raise ValueError(f"Invalid monitor_type: {monitor_type!r}")
    ts = _now_ts(now)
    settings = load_learning_settings(conn)
    alerted, severity, summary, should_downgrade = _evaluate_monitor(
        monitor_type,
        metrics,
        downgrade_lcb_floor_r=settings.downgrade_lcb_floor_r,
        max_drawdown_pct=settings.max_drawdown_pct,
        strategy_id=strategy_id,
    )
    if not alerted:
        return {
            "alerted": False,
            "monitor_type": monitor_type,
            "severity": severity,
            "summary": summary,
            "metrics": dict(metrics),
            "alert": None,
            "triggered_control": None,
        }

    triggered_control: dict[str, Any] | None = None
    if should_downgrade:
        scope_key = strategy_id or f"monitor:{monitor_type}"
        triggered_control = _apply_control_in_conn(
            store,
            conn,
            control_type="DOWNGRADE_TO_MONITOR",
            scope_key=scope_key,
            reason=summary,
            strategy_id=strategy_id,
            regime=regime,
            trigger_metric=dict(metrics),
            now=ts,
        )

    triggered_id = int(triggered_control["id"]) if triggered_control is not None else None
    cur = conn.execute(
        """INSERT INTO learning_drift_alerts (
            monitor_type, severity, summary, metrics_json, triggered_control_id, created_at
        ) VALUES (?, ?, ?, ?, ?, ?)""",
        (
            monitor_type,
            severity,
            summary,
            json.dumps(metrics, sort_keys=True),
            triggered_id,
            ts,
        ),
    )
    alert_row = conn.execute(
        "SELECT * FROM learning_drift_alerts WHERE id=?",
        (cur.lastrowid,),
    ).fetchone()
    alert = _row_to_alert_dict(alert_row)

    store.audit(
        "learning_drift_alert_recorded",
        {
            "alert_id": alert["id"],
            "monitor_type": monitor_type,
            "severity": severity,
            "summary": summary,
            "strategy_id": strategy_id,
            "regime": regime,
            "triggered_control_id": triggered_id,
        },
        conn,
        actor="drift_monitor",
    )
    return {
        "alerted": True,
        "monitor_type": monitor_type,
        "severity": severity,
        "summary": summary,
        "metrics": dict(metrics),
        "alert": alert,
        "triggered_control": triggered_control,
    }


def run_drift_monitor(
    store,
    monitor_type: str,
    metrics: dict[str, Any],
    *,
    strategy_id: str | None = None,
    regime: str | None = None,
    now: int | None = None,
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """Run one of the 6 drift monitors, persist alerts, and trigger cautionary controls."""
    if monitor_type not in MONITOR_TYPES:
        raise ValueError(f"Invalid monitor_type: {monitor_type!r}")
    if conn is not None:
        return _run_drift_monitor_in_conn(
            store,
            conn,
            monitor_type,
            metrics,
            strategy_id=strategy_id,
            regime=regime,
            now=now,
        )
    with store.connect() as c:
        return _run_drift_monitor_in_conn(
            store,
            c,
            monitor_type,
            metrics,
            strategy_id=strategy_id,
            regime=regime,
            now=now,
        )


def apply_repeated_failure_cooldown(
    store,
    scope_key: str,
    failure_count: int,
    *,
    threshold: int = 3,
    reason: str = "repeated validated failures",
    conn: sqlite3.Connection | None = None,
) -> dict[str, Any] | None:
    """Apply a COOLDOWN control once failure_count reaches or exceeds threshold."""
    if failure_count < threshold:
        return None
    return apply_control(
        store,
        control_type="COOLDOWN",
        scope_key=scope_key,
        reason=reason,
        trigger_metric={"failure_count": failure_count, "threshold": threshold},
        conn=conn,
    )
