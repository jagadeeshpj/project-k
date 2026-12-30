"""Allowlisted projection for externally authorized analyst inference."""

import json
from math import isfinite
import re
from urllib.parse import urlsplit

from backend.activity import label
from backend.investor_analysis import LATEST_KEYS, SERIES

YOY_KEYS = ("revenue_pct", "net_profit_pct", "operating_margin_pp")
OWNERSHIP_SERIES = frozenset(SERIES.values())  # promoters, fii, dii, mutual_funds


def numeric(data, fields):
    return {field: data[field] for field in fields if isinstance(data.get(field), (int, float))
            and not isinstance(data[field], bool) and isfinite(data[field])}


def pattern(value, shape):
    return label(value, "—") if isinstance(value, str) and re.fullmatch(shape, value) else "—"


def day(value):
    return pattern(str(value or "")[:10], r"\d{4}-\d{2}-\d{2}")


def number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value) else None


def choice(value, allowed):
    return value if isinstance(value, str) and value in allowed else None


def period(block):
    if not isinstance(block, dict):
        return None
    return {**{key: number(block.get(key)) for key in LATEST_KEYS if key != "period_ending" and number(block.get(key)) is not None},
            "period_ending": day(block.get("period_ending"))}


def earnings_block(raw):
    flags = raw.get("flags")
    yoy = raw.get("yoy")
    return {"data_state": choice(raw.get("data_state"), {"FRESH", "STALE", "MISSING"}) or "MISSING",
            "reporting_period_end": day(raw.get("reporting_period_end")),
            "age_days": number(raw.get("age_days")),
            "latest": period(raw.get("latest")), "year_ago": period(raw.get("year_ago")), "ttm": period(raw.get("ttm")),
            "yoy": {key: number(yoy.get(key)) for key in YOY_KEYS if number(yoy.get(key)) is not None} if isinstance(yoy, dict) else None,
            "flags": [flag for flag in (flags if isinstance(flags, list) else [])
                      if choice(flag, {"ONE_OFF_PROFIT", "NO_OPERATING_LINE", "PROFIT_DOWN_YOY"})]}


def ownership_block(raw):
    series = raw.get("series") if isinstance(raw.get("series"), dict) else {}
    pledge = raw.get("pledge") if isinstance(raw.get("pledge"), dict) else None
    return {"available": raw.get("available") is True,
            "periods": [pattern(item, r"[A-Z][a-z]{2} \d{4}") for item in raw.get("periods", [])[:8]] if isinstance(raw.get("periods"), list) else [],
            "series": {pattern(name, r"[a-z_]{1,24}"): {"values": [number(item) for item in row.get("values", [])[:8]] if isinstance(row.get("values"), list) else [],
                                     "delta_pp": number(row.get("delta_pp")), "comparable": row.get("comparable") is True,
                                     "trend": choice(row.get("trend"), {"up", "down", "flat"})}
                       for name, row in list(series.items())[:8] if name in OWNERSHIP_SERIES and isinstance(row, dict)},
            "pledge": {"value": number(pledge.get("value")), "delta_pp": number(pledge.get("delta_pp")),
                       "comparable": pledge.get("comparable") is True} if pledge else None}


def financial_metrics(body):
    accepted = {"revenue", "sales", "totalrevenue", "netincome", "netprofit", "operatingincome", "eps",
                "ebitda", "operatingprofit", "depreciation", "costofrevenue", "profitbeforetax"}
    values = {}

    def visit(item, depth=0):
        if depth >= 6 or len(values) >= 12:
            return
        if isinstance(item, dict):
            for key, value in list(item.items())[:35]:
                metric = "".join(char for char in key.lower() if char.isalpha())
                if metric in accepted and isinstance(value, (int, float)) and isfinite(value):
                    values.setdefault(metric, value)
                elif isinstance(value, (list, dict)):
                    visit(value, depth + 1)
        elif isinstance(item, list):
            for value in item[:5]:
                visit(value, depth + 1)

    visit(body)
    return values


def cloud_bundle(bundle):
    result = {"symbol": label(bundle.get("symbol")), "evidence": {}}
    source = bundle.get("evidence", {})
    target = result["evidence"]
    if "market" in source:
        indicators = source["market"].get("indicators", {})
        metrics = numeric(indicators, ("return_pct", "bar_volatility_pct", "relative_volume", "completed_bars",
                                       "volume_acceleration", "rvol_tod_sessions",
                                       "today_cum_volume", "adv20_daily", "rvol_cum_tod", "bar_rvol",
                                       "vwap_distance_pct", "day_move_from_open_pct", "intraday_range_pos_pct"))
        for rvol_field in ("rvol_tod", "rvol_tod_median"):
            raw_rv = indicators.get(rvol_field) if isinstance(indicators, dict) else None
            if raw_rv == "MISSING":
                metrics[rvol_field] = "MISSING"
            elif number(raw_rv) is not None:
                metrics[rvol_field] = raw_rv
        det_raw = indicators.get("deterministic_metrics") if isinstance(indicators, dict) else None
        if isinstance(det_raw, dict):
            det_clean = {
                **numeric(det_raw, ("atr_pct", "rs_vs_index_pct", "cost_to_target_pct", "completed_bar_count",
                                    "vwap_distance_pct", "day_move_from_open_pct", "intraday_range_pos_pct")),
            }
            for field, allowed in (
                ("trend_state", {"UP", "DOWN", "FLAT"}),
                ("vwap_side", {"ABOVE", "BELOW", "AT"}),
                ("market_regime", {"BROAD_ADVANCE", "BROAD_DECLINE", "MIXED", "NEUTRAL", "TRENDING", "CHOPPY"}),
            ):
                picked = choice(det_raw.get(field), allowed)
                if picked is not None:
                    det_clean[field] = picked
            if det_clean:
                metrics["deterministic_metrics"] = det_clean
        if metrics:
            target["market"] = metrics
    if "news" in source:
        documents = []
        for item in source["news"].get("articles", [])[:4]:
            try:
                host = urlsplit(item.get("ref", "")).hostname
            except ValueError:
                continue
            domain = label(host, "")
            if domain:
                documents.append({"publisher": domain, "date": label(item.get("published_at", "")[:10]),
                                  "tags": [label(tag) for tag in item.get("tags", [])[:6]],
                                  "important": bool(item.get("important")), "kind": label(item.get("kind"), "headline")})
        if documents:
            target["news"] = {"documents": documents, "limitations": "Only publication details were cleared for cloud processing"}
    if "fundamental" in source:
        try:
            metrics = financial_metrics(json.loads(source["fundamental"].get("excerpt", "")))
        except (ValueError, TypeError):
            metrics = {}
        ratios = {item["name"]: item["company_value"] for item in source["fundamental"].get("ratios", [])
                  if item.get("name", "").casefold() in {"p/e", "p/b", "roe", "roce", "dividend yield", "debt/equity", "ev/ebitda", "eps"}
                  and isinstance(item.get("company_value"), (float, int)) and isfinite(item["company_value"])}
        if ratios:
            metrics["reported_ratios"] = ratios
        if metrics:
            if isinstance(source["fundamental"].get("earnings"), dict):
                target["fundamental"] = {**metrics, "earnings": earnings_block(source["fundamental"]["earnings"])}
            else:
                target["fundamental"] = metrics
    if isinstance(source.get("ownership"), dict):
        own = source["ownership"]
        target["ownership"] = ownership_block(own)
    if source.get("red_flags"):
        projected_flags = []
        for flag in source["red_flags"][:8]:
            item = ({key: label(flag.get(key)) for key in ("id", "code", "severity", "subject", "evidence_key")}
                    | {"as_of": label(str(flag.get("as_of") or "")[:10])}
                    | {"confirmed": bool(flag.get("confirmed"))}
                    | ({"message": label(flag.get("message"))} if flag.get("evidence_key") != "news" else {}))
            prov = flag.get("provenance")
            if isinstance(prov, dict):
                item["provenance"] = {
                    "primary_source": label(prov.get("primary_source")),
                    "latest_period": label(prov.get("latest_period")),
                    "prior_period": label(prov.get("prior_period")),
                    "comparable": bool(prov.get("comparable")),
                    "source_retrieved_at": label(str(prov.get("source_retrieved_at") or "")[:32]),
                    **numeric(prov, ("latest_value_pct", "prior_value_pct", "delta_pp")),
                }
            projected_flags.append(item)
        target["red_flags"] = projected_flags
    if "public_intelligence" in source:
        target["public_intelligence"] = [{"category": label(item.get("category")), "contradiction": bool(item.get("conflict")),
            **numeric(item, ("materiality", "published_at", "source_count"))} for item in source["public_intelligence"][:4]]
    return result


def research_backup_bundle(bundle):
    projected = cloud_bundle(bundle)
    evidence = projected["evidence"]
    allowed = {name: evidence[name] for name in ("market", "news") if name in evidence}
    fund = evidence.get("fundamental", {})
    fund_out = {}
    if fund.get("reported_ratios"):
        fund_out["reported_ratios"] = fund["reported_ratios"]
    if isinstance(fund.get("earnings"), dict):
        fund_out["earnings"] = fund["earnings"]
    if fund_out:
        allowed["fundamental"] = fund_out
    return {"symbol": projected["symbol"], "evidence": allowed}
