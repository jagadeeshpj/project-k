"""P7 — Deterministic Candidate Validator (NO LLM).

Enforces data provenance, look-ahead guards, chronological train/val/holdout
splitting, holdout locking, Indian cash-equity fee + slippage stress testing,
fixed-seed block bootstrap confidence intervals, and random-entry controls.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, is_dataclass
import hashlib
import json
import random
import sqlite3
import time
from typing import Any

from backend.cash_equity_costs import NSE_2026, equity_charges
from backend.learning.config import load_learning_settings
from backend.learning.provenance import assert_learning_eligible, is_excluded_source
from backend.learning.registry import get_code_version, trial_count

BEAT_PARENT_FORMULA = "cand_mean_r > parent_mean_r + (cand_ucb_r - cand_lcb_r) / 2.0"


class HoldoutLockError(ValueError):
    """Raised when attempting to re-evaluate an already-locked holdout window."""


@dataclass(frozen=True)
class SignalRecord:
    symbol: str
    decision_ts: int
    feature_ts: int
    outcome_ts: int
    gross_return_pct: float
    risk_r: float = 1.0
    price: float = 100.0
    notional_rupees: float = 2500.0
    product: str = "intraday"
    data_source: str = "SHADOW"
    parent_taken: bool = True
    candidate_taken: bool = True


def _as_signal_dict(signal: dict[str, Any] | SignalRecord) -> dict[str, Any]:
    if is_dataclass(signal) and not isinstance(signal, type):
        return asdict(signal)
    if isinstance(signal, dict):
        return dict(signal)
    raise TypeError(f"Expected SignalRecord or dict, got {type(signal).__name__}")


def check_no_lookahead(signals: list[dict[str, Any] | SignalRecord]) -> None:
    """Raise ValueError if any signal exhibits feature or outcome look-ahead."""
    for idx, raw in enumerate(signals):
        sig = _as_signal_dict(raw)
        decision_ts = sig["decision_ts"]
        feature_ts = sig["feature_ts"]
        outcome_ts = sig["outcome_ts"]
        symbol = sig.get("symbol", f"#{idx}")
        if feature_ts > decision_ts:
            raise ValueError(
                f"Look-ahead detected for {symbol}: feature_ts={feature_ts} > decision_ts={decision_ts}"
            )
        if outcome_ts <= decision_ts:
            raise ValueError(
                f"Look-ahead detected for {symbol}: outcome_ts={outcome_ts} <= decision_ts={decision_ts}"
            )


def compute_holdout_key(
    lineage_id: str,
    holdout_signals: list[dict[str, Any] | SignalRecord],
) -> str:
    """Return deterministic SHA-256 key binding lineage_id to holdout timestamps."""
    items = sorted(
        (str(_as_signal_dict(s)["symbol"]), int(_as_signal_dict(s)["decision_ts"]))
        for s in holdout_signals
    )
    payload = json.dumps({"lineage_id": str(lineage_id), "signals": items}, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def round_trip_cost_r(
    signal: dict[str, Any] | SignalRecord,
    *,
    slippage_bps: float = 5.0,
    spread_bps: float = 10.0,
    slippage_mult: float = 1.0,
) -> float:
    """Estimate round-trip transaction fees plus execution friction in R-multiples."""
    sig = _as_signal_dict(signal)
    risk_r = float(sig.get("risk_r", 1.0))
    if risk_r <= 0:
        raise ValueError(f"risk_r must be positive, got {risk_r}")
    notional_rupees = float(sig.get("notional_rupees", 2500.0))
    if notional_rupees <= 0:
        raise ValueError(f"notional_rupees must be positive, got {notional_rupees}")
    product_raw = str(sig.get("product", "intraday")).lower()
    product = "intraday" if product_raw == "intraday" else "delivery"
    turnover_paise = max(1, int(round(notional_rupees * 100.0)))

    buy_fee = equity_charges(
        turnover_paise,
        day=NSE_2026,
        product=product,
        side="BUY",
        exchange="NSE",
    ).total
    sell_fee = equity_charges(
        turnover_paise,
        day=NSE_2026,
        product=product,
        side="SELL",
        exchange="NSE",
    ).total
    fee_pct = ((buy_fee + sell_fee) / turnover_paise) * 100.0
    friction_pct = (float(spread_bps) + 2.0 * float(slippage_bps) * float(slippage_mult)) / 100.0
    return (fee_pct + friction_pct) / risk_r


def _percentile(sorted_values: list[float], pct: float) -> float:
    """Linear-interpolated percentile over a non-empty sorted list."""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    if n == 1:
        return float(sorted_values[0])
    pos = (max(0.0, min(100.0, float(pct))) / 100.0) * (n - 1)
    lo = int(pos)
    hi = min(lo + 1, n - 1)
    frac = pos - lo
    return float(sorted_values[lo] + frac * (sorted_values[hi] - sorted_values[lo]))


def block_bootstrap_ci(
    values: list[float],
    *,
    seed: int = 42,
    resamples: int = 500,
) -> tuple[float, float, float]:
    """Deterministic moving-block bootstrap returning (mean, lcb_2_5, ucb_97_5)."""
    n = len(values)
    if n == 0:
        return (0.0, 0.0, 0.0)
    vals = [float(v) for v in values]
    mean = sum(vals) / n
    if n == 1:
        return (mean, mean, mean)
    block_len = max(1, min(n, int(round(n ** (1.0 / 3.0)))))
    rng = random.Random(int(seed))
    boot_means: list[float] = []
    for _ in range(int(resamples)):
        total = 0.0
        count = 0
        while count < n:
            start = rng.randrange(n)
            take = min(block_len, n - count)
            for offset in range(take):
                total += vals[(start + offset) % n]
            count += take
        boot_means.append(total / n)
    boot_means.sort()
    return (mean, _percentile(boot_means, 2.5), _percentile(boot_means, 97.5))


def random_control_percentile(
    returns_r: list[float],
    n_selected: int,
    *,
    percentile: float = 95.0,
    seed: int = 42,
    trials: int = 300,
) -> float:
    """Deterministic random-entry control mean-R percentile over holdout universe."""
    n = len(returns_r)
    if n == 0 or n_selected <= 0 or trials <= 0:
        return 0.0
    k = min(int(n_selected), n)
    vals = [float(v) for v in returns_r]
    rng = random.Random(int(seed))
    trial_means = sorted(sum(rng.sample(vals, k)) / k for _ in range(int(trials)))
    return _percentile(trial_means, percentile)


def _max_drawdown_pct(returns_pct: list[float]) -> float:
    """Compute peak-to-trough percentage drawdown from sequential trade returns."""
    equity = 100.0
    peak = 100.0
    max_dd = 0.0
    for ret_pct in returns_pct:
        equity = max(0.0, equity * (1.0 + ret_pct / 100.0))
        if equity > peak:
            peak = equity
        if peak > 0.0:
            dd = ((peak - equity) / peak) * 100.0
            if dd > max_dd:
                max_dd = dd
    return max_dd


def _evaluate_subset(
    signals: list[dict[str, Any]],
    taken_key: str,
    *,
    slippage_bps: float,
    spread_bps: float,
    slippage_mult: float,
    seed: int,
    resamples: int,
) -> dict[str, Any]:
    taken = [s for s in signals if bool(s.get(taken_key, True))]
    if not taken:
        return {
            "trade_count": 0,
            "mean_r": 0.0,
            "lcb_r": 0.0,
            "ucb_r": 0.0,
            "net_return_pct": 0.0,
            "win_rate": 0.0,
            "max_drawdown_pct": 0.0,
            "turnover_rupees": 0.0,
        }
    net_rs: list[float] = []
    net_rets_pct: list[float] = []
    wins = 0
    turnover = 0.0
    for sig in taken:
        risk_r = float(sig.get("risk_r", 1.0))
        cost_r = round_trip_cost_r(
            sig,
            slippage_bps=slippage_bps,
            spread_bps=spread_bps,
            slippage_mult=slippage_mult,
        )
        gross_r = float(sig["gross_return_pct"]) / risk_r
        net_r = gross_r - cost_r
        net_ret_pct = net_r * risk_r
        net_rs.append(net_r)
        net_rets_pct.append(net_ret_pct)
        if net_r > 0.0:
            wins += 1
        turnover += float(sig.get("notional_rupees", 2500.0)) * 2.0

    mean_r, lcb_r, ucb_r = block_bootstrap_ci(net_rs, seed=seed, resamples=resamples)
    return {
        "trade_count": len(taken),
        "mean_r": round(mean_r, 6),
        "lcb_r": round(lcb_r, 6),
        "ucb_r": round(ucb_r, 6),
        "net_return_pct": round(sum(net_rets_pct), 6),
        "win_rate": round(wins / len(taken), 6),
        "max_drawdown_pct": round(_max_drawdown_pct(net_rets_pct), 6),
        "turnover_rupees": round(turnover, 2),
    }


def _window_summary(signals: list[dict[str, Any]]) -> dict[str, Any]:
    if not signals:
        return {"count": 0, "start_ts": None, "end_ts": None}
    return {
        "count": len(signals),
        "start_ts": int(signals[0]["decision_ts"]),
        "end_ts": int(signals[-1]["decision_ts"]),
    }


def _row_to_validation_dict(row: sqlite3.Row | tuple[Any, ...], columns: list[str] | None = None) -> dict[str, Any]:
    if isinstance(row, sqlite3.Row):
        data = dict(row)
    else:
        assert columns is not None
        data = dict(zip(columns, row))
    data["windows"] = json.loads(data["windows_json"])
    data["parameters"] = json.loads(data["parameters_json"])
    data["report"] = json.loads(data["report_json"])
    return data


def _validate_candidate_in_conn(
    store,
    conn: sqlite3.Connection,
    *,
    proposal_id: int | None = None,
    strategy_id: str,
    lineage_id: str,
    parent_version: str,
    candidate_version: str,
    parameters: dict[str, Any],
    signals: list[dict[str, Any] | SignalRecord],
    data_source: str = "SHADOW",
    seed: int = 42,
    slippage_bps: float = 5.0,
    spread_bps: float = 10.0,
    train_frac: float = 0.5,
    val_frac: float = 0.2,
    now: int | None = None,
) -> dict[str, Any]:
    norm_source = assert_learning_eligible(data_source)
    if not (0.0 < train_frac < 1.0) or not (0.0 <= val_frac < 1.0) or (train_frac + val_frac >= 1.0):
        raise ValueError("Invalid split fractions: require train_frac > 0, val_frac >= 0, train_frac + val_frac < 1.0")

    eligible: list[dict[str, Any]] = []
    excluded_count = 0
    for raw in signals:
        sig = _as_signal_dict(raw)
        sig_source = sig.get("data_source", norm_source)
        if is_excluded_source(sig_source, sig.get("symbol")):
            excluded_count += 1
            continue
        eligible.append(sig)

    check_no_lookahead(eligible)

    eligible.sort(key=lambda s: (int(s["decision_ts"]), str(s["symbol"])))
    n_total = len(eligible)
    train_end = int(n_total * train_frac)
    val_end = int(n_total * (train_frac + val_frac))
    train = eligible[:train_end]
    val = eligible[train_end:val_end]
    holdout = eligible[val_end:]
    n_holdout = len(holdout)

    windows = {
        "train": _window_summary(train),
        "val": _window_summary(val),
        "holdout": _window_summary(holdout),
    }

    settings = load_learning_settings(conn)
    code_ver = get_code_version()
    trials_in_lineage = trial_count(conn, lineage_id)
    holdout_key = compute_holdout_key(lineage_id, holdout)

    locked = conn.execute(
        "SELECT id FROM learning_validations WHERE holdout_key=?",
        (holdout_key,),
    ).fetchone()
    if locked is not None:
        raise HoldoutLockError("Holdout window is locked; evaluate on later period")

    ts = int(time.time()) if now is None else int(now)

    if n_total < settings.min_total_signals or n_holdout < settings.min_holdout_signals:
        report = {
            "llm_used": False,
            "lineage_id": lineage_id,
            "reason": "INSUFFICIENT_DATA",
            "sample_total": n_total,
            "min_total_signals": settings.min_total_signals,
            "sample_holdout": n_holdout,
            "min_holdout_signals": settings.min_holdout_signals,
            "excluded_count": excluded_count,
            "trial_count": trials_in_lineage,
            "beat_parent_formula": BEAT_PARENT_FORMULA,
        }
        outcome = "INSUFFICIENT_DATA"
    else:
        multipliers = (1.0, 1.5, 2.0)
        slippage_stress: dict[str, dict[str, Any]] = {}
        for mult in multipliers:
            label = f"{mult:.1f}x"
            slippage_stress[label] = {
                "candidate": _evaluate_subset(
                    holdout,
                    "candidate_taken",
                    slippage_bps=slippage_bps,
                    spread_bps=spread_bps,
                    slippage_mult=mult,
                    seed=seed,
                    resamples=settings.bootstrap_resamples,
                ),
                "parent": _evaluate_subset(
                    holdout,
                    "parent_taken",
                    slippage_bps=slippage_bps,
                    spread_bps=spread_bps,
                    slippage_mult=mult,
                    seed=seed,
                    resamples=settings.bootstrap_resamples,
                ),
            }

        cand_base = slippage_stress["1.0x"]["candidate"]
        parent_base = slippage_stress["1.0x"]["parent"]
        cand_plus50 = slippage_stress["1.5x"]["candidate"]

        holdout_universe_r = [
            float(s["gross_return_pct"]) / float(s.get("risk_r", 1.0))
            - round_trip_cost_r(
                s,
                slippage_bps=slippage_bps,
                spread_bps=spread_bps,
                slippage_mult=1.0,
            )
            for s in holdout
        ]
        random_ctrl_95 = random_control_percentile(
            holdout_universe_r,
            cand_base["trade_count"],
            percentile=settings.random_control_percentile,
            seed=seed,
            trials=300,
        )

        half_ci_width = (cand_base["ucb_r"] - cand_base["lcb_r"]) / 2.0
        required_parent_bar = parent_base["mean_r"] + half_ci_width

        checks = {
            "cand_lcb_r_gt_zero": cand_base["lcb_r"] > 0.0,
            "beats_parent_half_ci": cand_base["mean_r"] > required_parent_bar,
            "beats_random_control": cand_base["mean_r"] > random_ctrl_95,
            "positive_under_plus50_slippage": cand_plus50["mean_r"] > 0.0,
            "drawdown_within_limit": cand_base["max_drawdown_pct"] <= settings.max_drawdown_pct,
            "sample_sufficient": (
                n_total >= settings.min_total_signals and n_holdout >= settings.min_holdout_signals
            ),
        }
        outcome = "ACCEPT_FOR_REVIEW" if all(checks.values()) else "REJECT"

        report = {
            "llm_used": False,
            "lineage_id": lineage_id,
            "excluded_count": excluded_count,
            "trial_count": trials_in_lineage,
            "slippage_bps": slippage_bps,
            "spread_bps": spread_bps,
            "beat_parent_formula": BEAT_PARENT_FORMULA,
            "half_ci_width_r": round(half_ci_width, 6),
            "required_parent_bar_r": round(required_parent_bar, 6),
            "random_control": {
                "percentile": settings.random_control_percentile,
                "threshold_r": round(random_ctrl_95, 6),
                "n_selected": cand_base["trade_count"],
                "trials": 300,
                "seed": seed,
            },
            "slippage_stress": slippage_stress,
            "checks": checks,
            "max_drawdown_limit_pct": settings.max_drawdown_pct,
        }

    cur = conn.execute(
        """INSERT INTO learning_validations (
            proposal_id, strategy_id, candidate_version, parent_version,
            holdout_key, outcome, data_source, sample_total, sample_holdout,
            seed, code_version, windows_json, parameters_json, report_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            proposal_id,
            strategy_id,
            candidate_version,
            parent_version,
            holdout_key,
            outcome,
            norm_source,
            n_total,
            n_holdout,
            int(seed),
            code_ver,
            json.dumps(windows, sort_keys=True),
            json.dumps(parameters, sort_keys=True),
            json.dumps(report, sort_keys=True),
            ts,
        ),
    )

    if proposal_id is not None and outcome == "ACCEPT_FOR_REVIEW":
        conn.execute(
            "UPDATE learning_proposals SET status='VALIDATED' WHERE id=?",
            (proposal_id,),
        )

    record = _row_to_validation_dict(
        conn.execute(
            "SELECT * FROM learning_validations WHERE id=?",
            (cur.lastrowid,),
        ).fetchone()
    )

    store.audit(
        "learning_validation_completed",
        {
            "validation_id": record["id"],
            "proposal_id": proposal_id,
            "strategy_id": strategy_id,
            "lineage_id": lineage_id,
            "parent_version": parent_version,
            "candidate_version": candidate_version,
            "outcome": outcome,
            "sample_total": n_total,
            "sample_holdout": n_holdout,
            "holdout_key": holdout_key,
            "code_version": code_ver,
        },
        conn,
        actor="system",
    )
    return record


def validate_candidate(
    store,
    *,
    proposal_id: int | None = None,
    strategy_id: str,
    lineage_id: str,
    parent_version: str,
    candidate_version: str,
    parameters: dict[str, Any],
    signals: list[dict[str, Any] | SignalRecord],
    data_source: str = "SHADOW",
    seed: int = 42,
    slippage_bps: float = 5.0,
    spread_bps: float = 10.0,
    train_frac: float = 0.5,
    val_frac: float = 0.2,
    conn: sqlite3.Connection | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Deterministically validate a candidate strategy version against its frozen parent."""
    kwargs = dict(
        proposal_id=proposal_id,
        strategy_id=strategy_id,
        lineage_id=lineage_id,
        parent_version=parent_version,
        candidate_version=candidate_version,
        parameters=parameters,
        signals=signals,
        data_source=data_source,
        seed=seed,
        slippage_bps=slippage_bps,
        spread_bps=spread_bps,
        train_frac=train_frac,
        val_frac=val_frac,
        now=now,
    )
    if conn is not None:
        return _validate_candidate_in_conn(store, conn, **kwargs)
    with store.connect() as c:
        return _validate_candidate_in_conn(store, c, **kwargs)


def list_validations(
    conn: sqlite3.Connection,
    *,
    proposal_id: int | None = None,
    strategy_id: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """List validation records optionally filtered by proposal_id and/or strategy_id."""
    clauses: list[str] = []
    params: list[Any] = []
    if proposal_id is not None:
        clauses.append("proposal_id=?")
        params.append(proposal_id)
    if strategy_id is not None:
        clauses.append("strategy_id=?")
        params.append(strategy_id)
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(int(limit))
    rows = conn.execute(
        f"SELECT * FROM learning_validations{where} ORDER BY id DESC LIMIT ?",
        params,
    ).fetchall()
    return [_row_to_validation_dict(r) for r in rows]
