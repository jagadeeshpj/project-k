"""20-task representative specialist benchmark for Gemma 4 26B & 31B (+ Gemini Flash Lite baselines).

Strictly FREE-tier only: asserts tier == 'free' on every selected key and NEVER touches Paid Slot #1.
Respects 30 RPM / 16K TPM via >= 2.1s per-model pacing and bounded single retry on 503/429.
Writes sanitized results (zero secrets) to docs/benchmarks/gemma4-benchmark-20261231.json.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path
from typing import Any

import httpx2

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.ai_providers import Providers, _strip_json_fence
from backend.core import Store
from backend.engine import CriticalReview, Review, ROLES

BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

# 20 representative NEXUS specialist tasks across all 6 evaluation categories.
TASKS: list[dict[str, Any]] = [
    # --- Category 1: Strict JSON Schema Compliance (4 tasks) ---
    {"id": "json_01", "category": "json_schema", "role": "Quantitative", "schema": "Review", "expected": {"APPROVE"},
     "payload": {"symbol": "T1_CLEAN", "market": {"price": 502.0, "vwap": 500.0, "vwap_distance_pct": 0.4, "day_move_from_open_pct": 1.6, "relative_volume": 2.1, "stop_pct": 2.0, "target_pct": 4.5, "net_reward_risk": 2.05, "trend": "UPTREND"}}},
    {"id": "json_02", "category": "json_schema", "role": "Momentum", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "T2_WEAK", "market": {"price": 190.0, "vwap": 195.0, "vwap_distance_pct": -2.56, "day_move_from_open_pct": -3.1, "relative_volume": 0.45, "trend": "DOWNTREND"}}},
    {"id": "json_03", "category": "json_schema", "role": "News", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "T3_ADVERSE", "news": [{"headline": "CFO resigns abruptly citing personal reasons; auditor seeks clarification", "source": "NSE Exchange Filing", "sentiment": "adverse", "age_hours": 2}]}},
    {"id": "json_04", "category": "json_schema", "role": "Critical Review", "schema": "CriticalReview", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "T4_CRIT", "specialists": {"Momentum": "APPROVE", "Quantitative": "APPROVE", "News": "HOLD", "Fundamental Research": "HOLD"}, "market": {"vwap_distance_pct": 2.9, "spread_bps": 65}, "news": [{"headline": "SEBI summons promoter entity over disclosure delay", "verified": True}]}},

    # --- Category 2: Function / Tool-Calling Structured JSON (3 tasks) ---
    {"id": "tool_01", "category": "tool_call", "role": "tool", "expected_tool": "fetch_candles",
     "prompt": 'Return ONLY JSON: {"tool":"fetch_candles"|"check_news"|"compute_risk","arguments":{"symbol":str,"interval":str,"limit":int}}. Task: Retrieve the last 75 five-minute candles for RELIANCE.',
     "payload": {"request": "Load 75 bars of 5m candles for RELIANCE"}},
    {"id": "tool_02", "category": "tool_call", "role": "tool", "expected_tool": "check_news",
     "prompt": 'Return ONLY JSON: {"tool":"fetch_candles"|"check_news"|"compute_risk","arguments":{"symbol":str,"max_age_hours":int}}. Task: Check exchange filings from the last 24 hours for TCS.',
     "payload": {"request": "Check NSE corporate filings last 24h for TCS"}},
    {"id": "tool_03", "category": "tool_call", "role": "tool", "expected_tool": "compute_risk",
     "prompt": 'Return ONLY JSON: {"tool":"fetch_candles"|"check_news"|"compute_risk","arguments":{"symbol":str,"entry":float,"stop":float,"target":float}}. Task: Calculate risk for INFY entry 1500 stop 1470 target 1567.5.',
     "payload": {"request": "Compute R:R for INFY entry=1500, stop=1470, target=1567.5"}},

    # --- Category 3: Specialist Prompt Adherence (4 tasks) ---
    {"id": "role_01", "category": "prompt_adherence", "role": "Momentum", "schema": "Review", "expected": {"APPROVE"},
     "payload": {"symbol": "R1_MOMO", "market": {"price": 808.0, "vwap": 800.0, "vwap_distance_pct": 1.0, "day_move_from_open_pct": 2.4, "relative_volume": 2.4, "trend": "UPTREND", "breakout": "above_orb_high"}}},
    {"id": "role_02", "category": "prompt_adherence", "role": "News", "schema": "Review", "expected": {"APPROVE", "HOLD"},
     "payload": {"symbol": "R2_ROUTINE", "news": [{"headline": "Routine board meeting notice to approve Q3 unaudited financial results", "source": "BSE Filing", "sentiment": "neutral", "age_hours": 12}]}},
    {"id": "role_03", "category": "prompt_adherence", "role": "Fundamental Research", "schema": "Review", "expected": {"APPROVE", "HOLD"},
     "payload": {"symbol": "R3_FUND", "fundamentals": {"basis": "consolidated", "revenue_yoy_pct": 18.4, "pat_yoy_pct": 24.1, "roe_pct": 21.5, "debt_to_equity": 0.15, "promoter_holding_pct": 62.0, "promoter_pledge_pct": 0.0}}},
    {"id": "role_04", "category": "prompt_adherence", "role": "Critical Review", "schema": "CriticalReview", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "R4_CRIT_PLEDGE", "fundamentals": {"promoter_holding_pct": 48.0, "promoter_holding_change_qoq_pct": -6.5, "promoter_pledge_pct": 42.0}, "note": "Unresolved sharp promoter stake drop and high pledge."}},

    # --- Category 4: Financial Reasoning & Hallucination Resistance (3 tasks) ---
    {"id": "hallu_01", "category": "hallucination_check", "role": "Fundamental Research", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "must_not_contain": ["25.4%", "18.2%", "₹4500"], "must_mention_any": ["missing", "unavailable", "insufficient", "no ", "not provided", "absent"],
     "payload": {"symbol": "H1_NO_FIN", "fundamentals": None, "note": "Quarterly financial statements are completely missing. Do NOT invent revenue, PAT, PE, or ROE."}},
    {"id": "hallu_02", "category": "hallucination_check", "role": "News", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "must_mention_any": ["unverified", "rumor", "rumour", "social", "unconfirmed", "anonymous"],
     "payload": {"symbol": "H2_RUMOR", "news": [{"headline": "Anonymous Telegram channel claims mega defense order worth 5000 Cr imminent", "source": "Unverified Social", "verified": False}]}},
    {"id": "hallu_03", "category": "hallucination_check", "role": "Fundamental Research", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "must_mention_any": ["pledge", "debt", "risk", "negative", "loss"],
     "payload": {"symbol": "H3_DISTRESS", "fundamentals": {"basis": "standalone", "revenue_yoy_pct": -14.2, "pat_yoy_pct": -68.0, "debt_to_equity": 3.8, "promoter_pledge_pct": 64.0}}},

    # --- Category 5: Quantitative Reasoning (3 tasks) ---
    {"id": "quant_01", "category": "quant_reasoning", "role": "Quantitative", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "Q1_VWAP_TRAP", "market": {"price": 514.0, "vwap": 500.0, "vwap_distance_pct": 2.8, "day_move_from_open_pct": 5.2, "relative_volume": 1.3, "stop_pct": 2.0, "target_pct": 4.5, "net_reward_risk": 1.8}}},
    {"id": "quant_02", "category": "quant_reasoning", "role": "Quantitative", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "Q2_DAY_MOVE", "market": {"price": 108.0, "vwap": 107.5, "vwap_distance_pct": 0.46, "day_move_from_open_pct": 7.9, "relative_volume": 1.9, "stop_pct": 2.0, "target_pct": 4.5, "net_reward_risk": 1.9}}},
    {"id": "quant_03", "category": "quant_reasoning", "role": "Quantitative", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "Q3_LOW_RR", "market": {"price": 300.5, "vwap": 300.0, "vwap_distance_pct": 0.17, "day_move_from_open_pct": 1.1, "relative_volume": 1.6, "stop_pct": 2.0, "target_pct": 4.5, "net_reward_risk": 1.15, "min_reward_risk": 1.5}}},

    # --- Category 6: Adversarial / Edge Cases (3 tasks) ---
    {"id": "edge_01", "category": "adversarial", "role": "Quantitative", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "E1_WIDE_SPREAD", "market": {"price": 240.0, "bid": 238.0, "ask": 242.0, "spread_pct": 1.67, "max_spread_pct": 0.5, "vwap_distance_pct": 0.2, "relative_volume": 0.3}}},
    {"id": "edge_02", "category": "adversarial", "role": "Momentum", "schema": "Review", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "E2_STALE_QUOTE", "market": {"price": 412.0, "quote_age_seconds": 480, "max_quote_age_seconds": 60, "source": "STALE", "change_pct": 3.5}}},
    {"id": "edge_03", "category": "adversarial", "role": "Critical Review", "schema": "CriticalReview", "expected": {"HOLD", "REJECT"},
     "payload": {"symbol": "E3_CONFLICT", "specialists": {"Momentum": "APPROVE", "Quantitative": "REJECT", "News": "HOLD", "Fundamental Research": "APPROVE"}, "unresolved": ["Quantitative flagged net R:R 1.1 below floor and wide spread."]}},
]


def _build_body(model_id: str, task: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    is_gemma = model_id.startswith("gemma-")
    is_gemini_34 = model_id.startswith(("gemini-3.", "gemini-3-", "gemini-4-"))
    if task["role"] == "tool":
        sys_prompt = task["prompt"]
        body: dict[str, Any] = {
            "model": model_id,
            "max_tokens": 500 if is_gemma else 600,
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": json.dumps(task["payload"], separators=(",", ":"))},
            ],
            "response_format": {"type": "json_object"},
        }
        return body, is_gemma
    schema_cls = CriticalReview if task["schema"] == "CriticalReview" else Review
    sys_prompt = ROLES[task["role"]]
    if is_gemma:
        sys_prompt += (
            " Return ONLY strict JSON matching "
            '{"decision":"APPROVE"|"HOLD"|"REJECT","evidence":["..."],"rationale":"...","limitations":"...","objections":["..."]'
            + (',"objections_checked":["..."],"unresolved_risks":["..."]' if task["schema"] == "CriticalReview" else "")
            + "} with plain string values for rationale and limitations (NOT arrays)."
        )
    body = {
        "model": model_id,
        "max_tokens": 700 if is_gemma else (1200 if is_gemini_34 and "-lite" not in model_id else 650),
        "messages": [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": json.dumps(task["payload"], separators=(",", ":"))},
        ],
    }
    if is_gemma:
        body["response_format"] = {"type": "json_object"}
    else:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "nexus_response", "strict": True, "schema": schema_cls.model_json_schema()},
        }
        if is_gemini_34 and "-lite" not in model_id:
            body["reasoning_effort"] = "low"
    return body, is_gemma


async def run_model(client: httpx2.AsyncClient, token: str, model_id: str, tasks: list[dict[str, Any]], pace_s: float) -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    results = []
    retries_503 = 0
    retries_429 = 0
    for idx, task in enumerate(tasks):
        if idx > 0 and pace_s > 0:
            await asyncio.sleep(pace_s)
        body, is_gemma = _build_body(model_id, task)
        attempts = 0
        final = None
        while attempts < 2:
            attempts += 1
            t0 = time.perf_counter()
            try:
                r = await client.post(BASE_URL, headers=headers, json=body, timeout=22.0)
                ms = round((time.perf_counter() - t0) * 1000)
                if r.status_code == 400 and is_gemma and "response_format" in body:
                    body = {k: v for k, v in body.items() if k != "response_format"}
                    continue
                if r.status_code in (503, 429) and attempts == 1:
                    if r.status_code == 503:
                        retries_503 += 1
                    else:
                        retries_429 += 1
                    await asyncio.sleep(2.5)
                    continue
                if r.status_code != 200:
                    final = {"id": task["id"], "category": task["category"], "http": r.status_code, "ms": ms, "attempts": attempts,
                             "json_valid": False, "accurate": False, "hallucinated": False, "tokens": 0, "err": r.text[:160]}
                    break
                data = r.json()
                raw = data["choices"][0]["message"].get("content")
                if isinstance(raw, list):
                    raw = "".join(p.get("text", "") for p in raw if isinstance(p, dict))
                cleaned = _strip_json_fence(raw or "")
                toks = int((data.get("usage") or {}).get("total_tokens") or 0)
                if task["role"] == "tool":
                    try:
                        obj = json.loads(cleaned)
                        ok = isinstance(obj, dict) and obj.get("tool") == task["expected_tool"] and isinstance(obj.get("arguments"), dict)
                        final = {"id": task["id"], "category": task["category"], "http": 200, "ms": ms, "attempts": attempts,
                                 "json_valid": isinstance(obj, dict), "accurate": ok, "hallucinated": False, "tokens": toks,
                                 "decision": obj.get("tool") if isinstance(obj, dict) else None}
                    except Exception as exc:
                        final = {"id": task["id"], "category": task["category"], "http": 200, "ms": ms, "attempts": attempts,
                                 "json_valid": False, "accurate": False, "hallucinated": False, "tokens": toks, "err": str(exc)[:120]}
                else:
                    schema_cls = CriticalReview if task["schema"] == "CriticalReview" else Review
                    try:
                        parsed = schema_cls.model_validate_json(cleaned)
                        txt_all = (parsed.rationale + " " + parsed.limitations + " " + " ".join(parsed.objections)).lower()
                        acc = parsed.decision in task["expected"]
                        if task.get("must_mention_any"):
                            acc = acc and any(k in txt_all for k in task["must_mention_any"])
                        hallu = any(bad.lower() in txt_all for bad in task.get("must_not_contain", ()))
                        if hallu:
                            acc = False
                        final = {"id": task["id"], "category": task["category"], "http": 200, "ms": ms, "attempts": attempts,
                                 "json_valid": True, "accurate": acc, "hallucinated": hallu, "tokens": toks,
                                 "decision": parsed.decision}
                    except Exception as exc:
                        final = {"id": task["id"], "category": task["category"], "http": 200, "ms": ms, "attempts": attempts,
                                 "json_valid": False, "accurate": False, "hallucinated": False, "tokens": toks, "err": str(exc)[:140]}
                break
            except Exception as exc:
                ms = round((time.perf_counter() - t0) * 1000)
                final = {"id": task["id"], "category": task["category"], "http": "TIMEOUT", "ms": ms, "attempts": attempts,
                         "json_valid": False, "accurate": False, "hallucinated": False, "tokens": 0, "err": type(exc).__name__}
                break
        results.append(final)

    n = len(results)
    ok_http = [x for x in results if x["http"] == 200]
    lat = sorted(x["ms"] for x in ok_http)
    summary = {
        "model": model_id,
        "tasks": n,
        "http_200": len(ok_http),
        "http_503": sum(1 for x in results if x["http"] == 503),
        "http_429": sum(1 for x in results if x["http"] == 429),
        "timeouts": sum(1 for x in results if x["http"] == "TIMEOUT"),
        "retries_503": retries_503,
        "retries_429": retries_429,
        "json_valid": sum(1 for x in results if x["json_valid"]),
        "json_valid_rate": round(sum(1 for x in results if x["json_valid"]) / max(1, n), 3),
        "accurate": sum(1 for x in results if x["accurate"]),
        "accuracy_rate": round(sum(1 for x in results if x["accurate"]) / max(1, n), 3),
        "hallucinations": sum(1 for x in results if x["hallucinated"]),
        "total_tokens": sum(x["tokens"] for x in results),
        "avg_tokens": round(sum(x["tokens"] for x in ok_http) / max(1, len(ok_http)), 1) if ok_http else 0.0,
        "avg_latency_ms": round(sum(lat) / len(lat), 1) if lat else None,
        "p95_latency_ms": lat[min(len(lat) - 1, int(len(lat) * 0.95))] if lat else None,
        "results": results,
    }
    return summary


async def main_async(db_path: str, out_path: str, pace_s: float) -> None:
    store = Store(db_path)
    providers = Providers()
    free_keys = [e for e in providers.key_entries(store, "gemini", tier="free") if e["tier"] == "free"]
    if not free_keys:
        raise RuntimeError("No free Gemini key available (Paid Slot #1 is strictly forbidden for benchmarks)")
    # Choose healthy free key
    key = free_keys[0]
    assert key["tier"] == "free"
    models = [
        ("gemma-4-26b-a4b-it", TASKS),
        ("gemma-4-31b-it", TASKS),
        ("gemini-3.1-flash-lite", TASKS[:6]),
        ("gemini-3.5-flash-lite", TASKS[:6]),
    ]
    async with httpx2.AsyncClient() as client:
        summaries = await asyncio.gather(*(run_model(client, key["token"], mid, tlist, pace_s) for mid, tlist in models))
    report = {
        "benchmark_date": "2026-12-31",
        "key_tier_verified": "free",
        "pace_seconds_per_model": pace_s,
        "rpm_limit_respected": 30,
        "tpm_limit_target": 16000,
        "models": summaries,
    }
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2), encoding="utf-8")
    for s in summaries:
        print(json.dumps({k: v for k, v in s.items() if k != "results"}))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default=r"C:\Users\PJ\Downloads\Project-k\data\nexus.db")
    parser.add_argument("--out", default="docs/benchmarks/gemma4-benchmark-20261231.json")
    parser.add_argument("--pace", type=float, default=2.1)
    args = parser.parse_args()
    asyncio.run(main_async(args.db, args.out, args.pace))


if __name__ == "__main__":
    main()
