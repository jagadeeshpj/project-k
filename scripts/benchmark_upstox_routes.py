"""Benchmark the Upstox market-quote read path: Analytics token vs Algo token vs both (split in half, in parallel).

NOT run by tests or CI. Run it yourself on the personal laptop, with real tokens, after reading this:
  - GET only (full market quotes + the public instrument master). No other endpoint, no other verb.
  - Refuses without --i-have-approval, in fixture mode, without both saved tokens, or with --out inside this repo.
  - Per size: 1 warm-up per route, then >= 20 measured reps in randomized order across routes. Pauses between calls
    (default 1 s); a 429 is recorded and the run backs off for Retry-After (max 60 s), never retried or hammered.
  - Output (JSON) goes to --out, outside the repo: median/p95/p99 ms, HTTP codes, requested vs returned counts,
    rate-limit headers, 429 count. Tokens are never written.
  python scripts/benchmark_upstox_routes.py --i-have-approval --out C:\\Users\\me\\bench-routes.json
"""
import argparse
import gzip
import json
import os
import random
import statistics
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SIZES = (10, 50, 100, 250, 500)
ROUTES = ("analytics", "algo", "both")
API = "https://api.upstox.com"
QUOTES = "/v3/market-quote/quotes"
MASTER = "https://assets.upstox.com/market-quote/instruments/exchange/NSE.json.gz"
RATE_HEADERS = ("x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset", "retry-after")


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--i-have-approval", action="store_true", dest="approved", help="required: you approve real read-only calls")
    p.add_argument("--out", type=Path, required=True, help="result JSON path (must be outside the repository)")
    p.add_argument("--reps", type=int, default=20, help="measured reps per size and route (>= 20)")
    p.add_argument("--pause", type=float, default=1.0, help="seconds between calls (>= 0.2)")
    p.add_argument("--sizes", type=lambda s: tuple(int(x) for x in s.split(",")), default=SIZES)
    p.add_argument("--seed", type=int, default=None)
    return p.parse_args(argv)


def refusal(args, *, analytics_token, algo_token) -> str | None:
    """Why the run must not start (None = ok). Pure: no I/O, no network."""
    if not args.approved:
        return "Refusing: pass --i-have-approval to make real read-only Upstox calls"
    if os.environ.get("NEXUS_MARKET_MODE") == "fixture":
        return "Refusing: fixture mode never uses the network"
    if args.reps < 20:
        return "Refusing: at least 20 measured reps per size are required"
    if args.pause < 0.2:
        return "Refusing: pause must be at least 0.2 s"
    if not args.sizes or any(not 1 <= s <= 500 for s in args.sizes):
        return "Refusing: sizes must be between 1 and 500 (one quote call each)"
    target = args.out.resolve()
    if target == REPO or REPO in target.parents:
        return "Refusing: --out must be outside the repository"
    if not analytics_token or not algo_token:
        return "Refusing: both the Analytics and the Algo data tokens must be saved first"
    return None


def percentile(values, q):
    ordered = sorted(values)
    return ordered[max(0, -(-len(ordered) * q // 100) - 1)]


def summarize(samples):
    ms = [s["ms"] for s in samples]
    codes = {}
    for s in samples:
        codes[str(s["status"])] = codes.get(str(s["status"]), 0) + 1
    return {"n": len(ms), "median_ms": statistics.median(ms), "p95_ms": percentile(ms, 95), "p99_ms": percentile(ms, 99),
            "http_codes": codes, "requested": sum(s["requested"] for s in samples), "returned": sum(s["returned"] for s in samples),
            "429s": codes.get("429", 0), "rate_limit_headers": [s["headers"] for s in samples if s["headers"]][-3:]}


def call(client, token, keys):
    """One GET of full quotes; never raises on HTTP status. Returns a sample dict."""
    started = time.perf_counter()
    response = client.get(API + QUOTES, params={"instrument_key": ",".join(keys)},
                          headers={"Accept": "application/json", "Authorization": "Bearer " + token})
    ms = round((time.perf_counter() - started) * 1000, 1)
    returned = 0
    if response.status_code == 200:
        data = response.json().get("data")
        returned = len(data) if isinstance(data, dict) else 0
    return {"ms": ms, "status": response.status_code, "requested": len(keys), "returned": returned,
            "headers": {h: response.headers[h] for h in RATE_HEADERS if h in response.headers}}


def measure(route, client, tokens, keys):
    if route != "both":
        return call(client, tokens[route], keys)
    half = len(keys) // 2 or 1
    started = time.perf_counter()
    with ThreadPoolExecutor(2) as pool:  # wall time of the split pair, as the app would run it
        parts = list(pool.map(lambda a: call(client, tokens[a[0]], a[1]), (("analytics", keys[:half]), ("algo", keys[half:] or keys[:1]))))
    return {"ms": round((time.perf_counter() - started) * 1000, 1), "status": max(p["status"] for p in parts),
            "requested": sum(p["requested"] for p in parts), "returned": sum(p["returned"] for p in parts),
            "headers": {k: v for p in parts for k, v in p["headers"].items()}}


def run(args, tokens):
    import httpx2
    rng = random.Random(args.seed)
    with httpx2.Client(timeout=15, follow_redirects=False, trust_env=False) as client:
        rows = json.loads(gzip.decompress(client.get(MASTER).content))
        keys = [r["instrument_key"] for r in rows if r.get("segment") == "NSE_EQ" and r.get("instrument_type") == "EQ"][:max(args.sizes)]
        if len(keys) < max(args.sizes):
            raise SystemExit("Instrument master returned too few equities")
        results = {}
        for size in args.sizes:
            subset = keys[:size]
            for route in ROUTES:  # warm-up, not recorded
                measure(route, client, tokens, subset)
                time.sleep(args.pause)
            order = [r for r in ROUTES for _ in range(args.reps)]
            rng.shuffle(order)
            samples = {r: [] for r in ROUTES}
            for route in order:
                sample = measure(route, client, tokens, subset)
                samples[route].append(sample)
                wait = sample["headers"].get("retry-after", "")
                time.sleep(args.pause if sample["status"] != 429 else min(60, int(wait) if wait.isdecimal() else 5))
            results[str(size)] = {r: summarize(v) for r, v in samples.items()}
    return results


def main(argv=None) -> int:
    args = parse_args(argv)
    sys.path.insert(0, str(REPO))
    from backend.upstox_algo_data import algo_vault
    from backend.upstox_secret import WindowsTokenStore
    tokens = {}
    if args.approved:  # tokens are only unlocked once the user has approved
        try:
            tokens = {"analytics": WindowsTokenStore().load(), "algo": algo_vault().load()}
        except OSError:
            tokens = {}
    problem = refusal(args, analytics_token=tokens.get("analytics"), algo_token=tokens.get("algo"))
    if problem:
        print(problem, file=sys.stderr)
        return 2
    results = run(args, tokens)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({"finished": time.strftime("%Y-%m-%dT%H:%M:%S"), "reps": args.reps, "sizes": args.sizes,
                                    "results": results}, indent=2), encoding="utf-8")
    print(f"Wrote {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
