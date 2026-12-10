"""Allowlisted projection for externally authorized analyst inference."""

import json
from math import isfinite
from urllib.parse import urlsplit

from backend.activity import label


def numeric(data, fields):
    return {field: data[field] for field in fields if isinstance(data.get(field), (int, float))
            and not isinstance(data[field], bool) and isfinite(data[field])}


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
        metrics = numeric(source["market"].get("indicators", {}), ("return_pct", "bar_volatility_pct", "relative_volume", "completed_bars"))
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
                documents.append({"publisher": domain, "date": label(item.get("published_at", "")[:10])})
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
            target["fundamental"] = metrics
    if "public_intelligence" in source:
        target["public_intelligence"] = [{"category": label(item.get("category")), "contradiction": bool(item.get("conflict")),
            **numeric(item, ("materiality", "published_at", "source_count"))} for item in source["public_intelligence"][:4]]
    return result


def research_backup_bundle(bundle):
    projected = cloud_bundle(bundle)
    evidence = projected["evidence"]
    allowed = {name: evidence[name] for name in ("market", "news") if name in evidence}
    ratios = evidence.get("fundamental", {}).get("reported_ratios")
    if ratios:
        allowed["fundamental"] = {"reported_ratios": ratios}
    return {"symbol": projected["symbol"], "evidence": allowed}
