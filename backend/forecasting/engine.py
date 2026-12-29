"""Pure scenario maths (stdlib only: numpy is not installed in the project venv). Input: daily closes (oldest first). Output: plain dicts. Deterministic for a given seed."""

from datetime import timedelta
from itertools import accumulate
import math
import random
import statistics
import zlib

LABEL = "Statistical scenario from past prices, not a forecast or advice. Past behaviour may not repeat."
HORIZONS = {"5D": 5, "1M": 21, "3M": 63, "6M": 126, "1Y": 252}  # trading days
MIN_RETURNS = 252        # about one trading year of daily log returns; fewer gives unstable percentiles
WF_MIN_TRAIN = 126       # walk-forward: smallest training window
WF_MIN_ORIGINS = 10      # fewer test origins than this is reported as insufficient, not as a score
Z80 = 1.2815515655446004  # p10/p90 of a normal
PATHS, WF_PATHS = 4000, 400
EWMA_LAMBDA = 0.94
CONE_WINDOWS = (10, 21, 42, 63, 126, 252)
METHODS = ("naive", "drift", "ewma", "bootstrap")


def seed_for(symbol, days):
    return zlib.crc32(f"{symbol}:{days}".encode())


def log_returns(closes):
    if len(closes) < 2 or not all(math.isfinite(x) and x > 0 for x in closes):
        raise ValueError("closes must be positive finite numbers")
    return [math.log(b / a) for a, b in zip(closes, closes[1:])]


def pct(values, q):
    """Linear-interpolated percentile (same definition as numpy's default); values need not be sorted."""
    v = sorted(values)
    k = (len(v) - 1) * q / 100
    f = math.floor(k)
    return v[f] + (v[min(f + 1, len(v) - 1)] - v[f]) * (k - f)


def ewma_sigma(r, lam=EWMA_LAMBDA):
    """RiskMetrics recursion; seeded with the sample variance of the first 30 returns."""
    var = statistics.pvariance(r[:30] if len(r) >= 30 else r)
    for x in r:
        var = lam * var + (1 - lam) * x * x
    return math.sqrt(var)


def interval_methods(r, last, h, rng, paths):
    """Point (p50) and p10/p90 terminal price per method, using only returns r."""
    mu, sd = statistics.fmean(r), statistics.stdev(r)
    se = ewma_sigma(r)
    band = lambda centre, s: (last * math.exp(centre - Z80 * s * math.sqrt(h)), last * math.exp(centre), last * math.exp(centre + Z80 * s * math.sqrt(h)))
    sums = [sum(rng.choices(r, k=h)) for _ in range(paths)]
    lo, mid, hi = (last * math.exp(pct(sums, q)) for q in (10, 50, 90))
    return {"naive": band(0.0, sd), "drift": band(mu * h, sd), "ewma": band(0.0, se),
            "bootstrap": (float(lo), float(mid), float(hi))}


def walk_forward(closes, h, symbol):
    """Expanding-window backtest at evenly spaced origins; compares each method's p50 and p10-p90 band with the realised price h days later."""
    c = closes
    r = log_returns(c)
    first, last_origin = WF_MIN_TRAIN, len(r) - h  # origin i uses r[:i], c[i] is the last known close, c[i+h] the outcome
    if last_origin - first + 1 < WF_MIN_ORIGINS:
        return {"status": "insufficient", "horizon_days": h, "reason": f"Needs at least {WF_MIN_TRAIN + h + WF_MIN_ORIGINS - 1} daily returns for a walk-forward check at this horizon; have {len(r)}.", "methods": {}}
    count = min(40, last_origin - first + 1)
    origins = sorted({first + round(k * (last_origin - first) / (count - 1)) for k in range(count)})
    rng = random.Random(seed_for(symbol, h) + 1)
    rows = {m: {"hit": 0, "err": [], "width": []} for m in METHODS}
    for i in origins:
        res = interval_methods(r[:i], float(c[i]), h, rng, WF_PATHS)
        actual = float(c[i + h])
        for m, (lo, mid, hi) in res.items():
            rows[m]["hit"] += lo <= actual <= hi
            rows[m]["err"].append(abs(actual - mid))
            rows[m]["width"].append((hi - lo) / float(c[i]) * 100)
    n = len(origins)
    naive_mae = statistics.fmean(rows["naive"]["err"])
    out = {}
    for m, v in rows.items():
        mae = statistics.fmean(v["err"])
        out[m] = {"interval_coverage_pct": round(100 * v["hit"] / n, 1), "nominal_coverage_pct": 80.0, "mae": round(mae, 4),
                  "mae_vs_naive": round(mae / naive_mae, 4) if naive_mae else None, "mean_interval_width_pct": round(statistics.fmean(v["width"]), 2)}
    return {"status": "ok", "horizon_days": h, "n_origins": n, "min_train_returns": WF_MIN_TRAIN, "methods": out,
            "notes": ["Expanding training window; the outcome is the actual close h trading days after each origin.",
                      "Origins overlap when spaced closer than the horizon, so these scores are noisy and optimistic about precision.",
                      "mae_vs_naive below 1 means the method's median beat 'price stays the same' on this history only."]}


def vol_cone(r):
    out = []
    for w in CONE_WINDOWS:
        if len(r) < w + 5:
            continue
        sq = [0.0] + list(accumulate(x * x for x in r))
        roll = [math.sqrt((sq[i + w] - sq[i]) / w) * math.sqrt(252) * 100 for i in range(len(r) - w + 1)]
        out.append({"window_days": w, "current": round(roll[-1], 2), "min": round(min(roll), 2), "p25": round(pct(roll, 25), 2),
                    "median": round(pct(roll, 50), 2), "p75": round(pct(roll, 75), 2), "max": round(max(roll), 2)})
    return out


def next_trading_dates(start, n):
    """Weekdays only; exchange holidays are ignored (documented in assumptions)."""
    d, out = start, []
    while len(out) < n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            out.append(d)
    return out


def forecast(symbol, closes, dates, horizon):
    """closes/dates: oldest first. Returns a result dict; status is 'ok' or 'refused'."""
    days = HORIZONS[horizon]
    base = {"symbol": symbol, "horizon": horizon, "horizon_days": days, "label": LABEL, "min_returns_required": MIN_RETURNS}
    n = len(closes) - 1
    window = {"start": dates[0].isoformat(), "end": dates[-1].isoformat()} if dates else None
    if n < MIN_RETURNS:
        return {**base, "status": "refused", "n_observations": max(n, 0), "data_window": window,
                "reason": f"Only {max(n, 0)} daily returns stored; at least {MIN_RETURNS} (about one trading year) are required for stable percentiles."}
    r = log_returns(closes)
    last = float(closes[-1])
    rng = random.Random(seed_for(symbol, days))
    paths = [list(accumulate(rng.choices(r, k=days))) for _ in range(PATHS)]
    q = [[last * math.exp(pct([p[i] for p in paths], x)) for i in range(days)] for x in (10, 50, 90)]
    stride = max(1, days // 63)
    idx = sorted(set(range(stride - 1, days, stride)) | {days - 1})
    when = next_trading_dates(dates[-1], days)
    fan = [{"t": 0, "date": dates[-1].isoformat(), "p10": last, "p50": last, "p90": last}] + [
        {"t": i + 1, "date": when[i].isoformat(), "p10": round(q[0][i], 2), "p50": round(q[1][i], 2), "p90": round(q[2][i], 2)} for i in idx]
    below = sum(p[-1] < 0 for p in paths) / PATHS
    res = interval_methods(r, last, days, random.Random(seed_for(symbol, days) + 2), PATHS)
    obs = {"n_observations": n, "data_window": window}
    assumptions = ["Daily log returns are treated as independent draws from the stored history (bootstrap); volatility clustering beyond EWMA is not modelled.",
                   "Includes the sample's own average drift in the bootstrap; a strong past trend therefore tilts the bull/base/bear paths.",
                   "No dividends, splits, costs, taxes, events or exchange holidays are modelled. Projected dates skip weekends only.",
                   f"Bear/base/bull are the 10th/50th/90th percentiles of {PATHS} simulated paths, so about 1 in 5 outcomes falls outside bear..bull."]
    methods = {m: {"method": m, "horizon": horizon, **obs, "p10": round(v[0], 2), "p50": round(v[1], 2), "p90": round(v[2], 2), "label": LABEL}
               for m, v in res.items()}
    methods["naive"]["assumptions"] = ["Median = last close; band width from the sample standard deviation of daily returns x sqrt(horizon)."]
    methods["drift"]["assumptions"] = ["Median = last close grown by the sample mean daily log return; same band width as naive."]
    methods["ewma"]["assumptions"] = [f"Zero drift; band from EWMA volatility (lambda {EWMA_LAMBDA}) x sqrt(horizon), normal quantiles."]
    methods["bootstrap"]["assumptions"] = assumptions[:1]
    return {**base, "status": "ok", **obs, "last_price": round(last, 2), "seed": seed_for(symbol, days), "assumptions": assumptions,
            "scenarios": {"bear": {"p": 10, "price": round(q[0][-1], 2)}, "base": {"p": 50, "price": round(q[1][-1], 2)}, "bull": {"p": 90, "price": round(q[2][-1], 2)}},
            "prob_below_start_pct": round(below * 100, 1), "fan": fan, "methods": methods,
            "volatility_cone": vol_cone(r), "walk_forward": walk_forward(closes, days, symbol)}
