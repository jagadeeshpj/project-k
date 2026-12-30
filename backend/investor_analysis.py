"""Deterministic investor analysis. Pure: no I/O, no clock, no engine imports."""
import json
import math
import re
from bisect import bisect_left, bisect_right
from datetime import date, datetime

LATEST_KEYS = ("period_ending", "revenue_cr", "operating_profit_cr", "net_profit_cr", "operating_margin_pct", "net_margin_pct")
SERIES = {"promoters": "promoters", "fii": "fii", "other_dii": "dii", "dii": "dii", "mutual_funds": "mutual_funds"}
TAG_KEYWORDS = {
    "results": ("results", "earnings", "quarterly", "profit", "revenue"),
    "management": ("ceo", "cfo", "resigns", "resignation", "appoints", "appointed", "chairman", "managing director"),
    "rating": ("upgrade", "downgrade", "rating", "target price"),
    "legal": ("sebi order", "show cause", "penalty", "litigation", "lawsuit"),
    "deal": ("acquires", "acquisition", "merger", "stake sale", "order win", "contract", "deal"),
    "capital": ("dividend", "buyback", "rights issue", "fund raise", "qip", "bonus", "stock split"),
    "governance": ("auditor resign", "auditor qualif", "qualified opinion", "default on", "defaults on", "defaulted",
                   "fraud", "forensic audit", "whistleblower", "related party concern", "pledge invocation",
                   "invocation of pledge", "pledge invoked"),
}
IMPORTANT_TAGS = {"results", "management", "governance", "legal"}


def _month_index(label):
    """'Sep 2026' -> months since year 0, or None."""
    try:
        d = datetime.strptime(label, "%b %Y")
    except (ValueError, TypeError):
        return None
    return d.year * 12 + d.month


def _adjacent(newer, older):
    a, b = _month_index(newer), _month_index(older)
    return a is not None and b is not None and a - b == 3


def _quarter_index(iso):
    d = date.fromisoformat(iso)
    return d.year * 12 + d.month


def _num(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    try:
        return v if math.isfinite(v) and abs(v) <= 1e15 else None
    except OverflowError:  # huge int -> float conversion
        return None


def _parse_period(v):
    """ISO date string -> date, or None for anything unparseable (never raises)."""
    if not isinstance(v, str):
        return None
    try:
        return date.fromisoformat(v)
    except ValueError:
        return None


def earnings_view(quarterly_rows, today, stale_after_days=135, retrieved_at=None):
    rows = sorted((r for r in (quarterly_rows if isinstance(quarterly_rows, (list, tuple)) else [])
                   if isinstance(r, dict) and _parse_period(r.get("period_ending")) is not None),
                  key=lambda r: _parse_period(r["period_ending"]), reverse=True)
    view = {"data_state": "MISSING", "reporting_period_end": None, "publication_at": None,
            "publication_note": "not supplied by source", "source_retrieved_at": retrieved_at, "age_days": None,
            "latest": None, "year_ago": None, "yoy": {}, "ttm": None, "flags": []}
    if not rows:
        return view
    cur = rows[0]
    age = (today - date.fromisoformat(cur["period_ending"])).days
    ago = next((r for r in rows if _quarter_index(r["period_ending"]) == _quarter_index(cur["period_ending"]) - 12), None)
    latest = {k: cur.get(k) if k == "period_ending" else _num(cur.get(k)) for k in LATEST_KEYS}
    view.update(data_state="STALE" if age > stale_after_days else "FRESH", reporting_period_end=cur["period_ending"],
                age_days=age, latest=latest, year_ago=({k: ago.get(k) if k == "period_ending" else _num(ago.get(k)) for k in LATEST_KEYS} if ago else None))
    yoy = {"revenue_pct": _num(cur.get("revenue_yoy_pct")), "net_profit_pct": _num(cur.get("earnings_yoy_pct"))}
    if ago and _num(latest["operating_margin_pct"]) is not None and _num(ago.get("operating_margin_pct")) is not None:
        yoy["operating_margin_pp"] = round(latest["operating_margin_pct"] - ago["operating_margin_pct"], 2)
    view["yoy"] = {k: v for k, v in yoy.items() if v is not None}
    last4 = rows[:4]
    if len(last4) == 4 and all(_quarter_index(last4[i]["period_ending"]) == _quarter_index(cur["period_ending"]) - 3 * i for i in range(4)):
        ttm = {}
        for key in ("revenue_cr", "operating_profit_cr", "net_profit_cr"):
            vals = [_num(r.get(key)) for r in last4]
            ttm[key] = round(sum(vals), 2) if None not in vals else None
        view["ttm"] = ttm
    op, net = _num(cur.get("operating_profit_cr")), _num(cur.get("net_profit_cr"))
    flags = view["flags"]
    if op is None:
        flags.append("NO_OPERATING_LINE")
    elif net is not None and net > op:
        flags.append("ONE_OFF_PROFIT")
    if ago and net is not None and _num(ago.get("net_profit_cr")) is not None and net < ago["net_profit_cr"]:
        flags.append("PROFIT_DOWN_YOY")
    return view


def _period_key(label):
    idx = _month_index(label)
    return (idx is None, -(idx or 0))


def _canon(label):
    """Whitespace-normalised label; parseable months become 'Sep 2026' whatever the case or padding."""
    n = " ".join(str(label).split())
    try:
        return datetime.strptime(n, "%b %Y").strftime("%b %Y")
    except ValueError:
        return n


def _collapse(hist, pick):
    """One value per period label (order kept). Duplicate labels with different numbers keep the worst case
    (`pick` = min/max) and mark the period conflicted, so deltas on it are never 'comparable'."""
    vals, bad, rep = {}, set(), {}
    for p, v in hist:
        idx = _month_index(p)
        k = idx if idx is not None else " ".join(str(p).casefold().split())  # case/whitespace-insensitive label
        label = rep.setdefault(k, " ".join(str(p).split()))
        if k in vals:
            bad.add(label)  # any duplicate label is a source conflict
        if v is not None:  # non-numeric values are ignored when picking the worst case
            vals[k] = v if vals.get(k) is None else pick(vals[k], v)
        else:
            vals.setdefault(k, None)
    return [(rep[k], vals[k]) for k in vals], bad


def ownership_view(share_holdings, retrieved_at=None):
    found, pledge_hist = {}, None
    for item in share_holdings if isinstance(share_holdings, list) else []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("category", "")).strip().casefold()
        raw = item.get("history")
        hist = [(_canon(h.get("period")), _num(h.get("value"))) for h in (raw if isinstance(raw, list) else [])
                if isinstance(h, dict) and h.get("period")]
        if not hist:
            continue
        hist.sort(key=lambda pv: _period_key(pv[0]))  # newest first; unparseable labels last
        if "pledge" in name:
            pledge_hist = _collapse(hist, max)
        elif name in SERIES:
            found[SERIES[name]] = _collapse(hist, min)
    periods = sorted(dict.fromkeys(p for h, _ in found.values() for p, _ in h), key=_period_key)[:4]

    def delta(hist, bad):
        vals, pers = dict(hist), [p for p, _ in hist]  # own periods, newest first
        if len(pers) < 2 or vals.get(pers[0]) is None or vals.get(pers[1]) is None:
            return None, False
        return round(vals[pers[0]] - vals[pers[1]], 2), _adjacent(pers[0], pers[1]) and not ({pers[0], pers[1]} & bad)

    series = {}
    for key, (hist, bad) in found.items():
        d, comparable = delta(hist, bad)
        series[key] = {"values": [dict(hist).get(p) for p in periods], "delta_pp": d, "comparable": comparable,
                       "trend": None if d is None else "flat" if abs(d) <= 0.25 else "up" if d > 0 else "down"}
    pledge = {"value": None, "note": "not reported"}
    if pledge_hist:
        d, comparable = delta(*pledge_hist)
        pledge = {"value": pledge_hist[0][0][1], "note": "reported", "delta_pp": d, "comparable": comparable}
    available = pledge["value"] is not None or any(v is not None for h, _ in found.values() for _, v in h)
    return {"available": available, "periods": periods, "series": series, "pledge": pledge,
            "source_retrieved_at": retrieved_at}


NEGATORS = {"no", "nil"}
# fail-closed: a rejection/reversal verb anywhere in the title disables negation ("Court rejects no-fraud plea")
_REVERSAL = re.compile(r"\b(?:rejects?|rejected|dismisse[sd]|refuse[sd]|overturn(?:s|ed)?|quash(?:es|ed)?|sets?[\s\-]+aside)\b")


CONJUNCTIONS = {"or", "nor"}  # "and" deliberately breaks the chain: "no fraud and auditor resigns" flags
_LINK_GAP = re.compile(r"[ \t\-]*")  # only spaces, tabs, hyphens may sit between chain links; anything else flags


def _clean(text, a, b):
    return _LINK_GAP.fullmatch(text[a:b]) is not None


def _neg_before(text, toks, by_end, neg, s):
    """Strict pattern NEG (any)? KW (CONJ KW)*: is the keyword starting at token `s` negated? Only complete
    keyword phrases may sit between the negator and the target, strictly alternating with or/nor.
    Any other word or clause punctuation stops the walk, so the keyword stays flagged."""
    i = s - 1
    if i < 0:
        return False
    if not _clean(text, toks[i][1], toks[s][0]):  # any punctuation/newline is a break: "no fraud, penalty" flags penalty
        return False
    w = toks[i][2]
    def negator(j):  # "without" negates only as the first word of the title ("Without any penalty")
        return toks[j][2] in NEGATORS or (toks[j][2] == "without" and j == 0)

    if w == "any" and i > 0 and _clean(text, toks[i - 1][1], toks[i][0]):
        return negator(i - 1)
    if negator(i):
        return True
    if w in CONJUNCTIONS and i > 0 and _clean(text, toks[i - 1][1], toks[i][0]):
        return any(neg[p] for p in by_end.get(i - 1, ()))
    return False


def _link_end(toks, starts, end):
    """Token index where a keyword match ends if it ends on a word boundary (usable as a chain link), else -1."""
    e = bisect_right(starts, end - 1) - 1
    return e if toks[e][1] == end else -1


def _matches(text):
    """tag -> first non-negated matching keyword (word-start match, case-insensitive). Scans the full text."""
    text = text.casefold()
    toks = [(m.start(), m.end(), m.group()) for m in re.finditer(r"[a-z0-9]+", text)]
    starts = [t[0] for t in toks]
    hits = {}
    for tag, kws in TAG_KEYWORDS.items():
        for k in kws:
            hits[tag, k] = [(bisect_left(starts, m.start()), _link_end(toks, starts, m.end()))
                            for m in re.finditer(r"\b" + re.escape(k), text)]
    by_end, neg = {}, {}
    reversed_ = _REVERSAL.search(text) is not None
    for s, e in sorted({o for occ in hits.values() for o in occ}):
        if s not in neg:
            neg[s] = not reversed_ and _neg_before(text, toks, by_end, neg, s)
        if e >= 0:
            by_end.setdefault(e, []).append(s)
    out = {}
    for (tag, k), occ in hits.items():
        if tag not in out and any(not neg[s] for s, _ in occ):
            out[tag] = k
    return out


def _title(article):
    return str(article.get("title") or article.get("headline") or "")


def tag_news(articles):
    out = []
    for a in articles if isinstance(articles, list) else []:
        if not isinstance(a, dict):
            continue
        text = _title(a)
        tags = list(_matches(text))
        important = bool(IMPORTANT_TAGS & set(tags)) or ("rating" in tags and "downgrade" in text.casefold())
        out.append({**a, "tags": tags, "important": important, "kind": a.get("kind") or "headline"})
    return out


def red_flags(earnings, ownership, news):
    flags, counts = [], {}

    def add(code, critical, subject, message, evidence_key, as_of, provenance=None):
        counts[code] = counts.get(code, 0) + 1
        entry = {"id": f"{code}:{counts[code]}", "code": code, "severity": "CRITICAL" if critical else "WARNING",
                 "confirmed": critical, "subject": subject, "message": message, "evidence_key": evidence_key,
                 "as_of": as_of}
        if provenance:
            entry["provenance"] = provenance
        flags.append(entry)

    as_of = (earnings or {}).get("reporting_period_end")
    messages = {"ONE_OFF_PROFIT": ("profit", "Net profit exceeds operating profit in the latest quarter."),
                "PROFIT_DOWN_YOY": ("profit", "Net profit is below the same quarter one year earlier."),
                "NO_OPERATING_LINE": ("operating", "No operating profit line is reported for this company.")}
    for code in (earnings or {}).get("flags", []):
        subject, message = messages[code]
        add(code, False, subject, message, "fundamental", as_of)
    own = ownership or {}
    periods_list = own.get("periods") or []
    period = periods_list[0] if periods_list else None
    prior_period = periods_list[1] if len(periods_list) > 1 else None
    retrieved_at = own.get("source_retrieved_at")
    promoters = (own.get("series") or {}).get("promoters") or {}
    if promoters.get("delta_pp") is not None and promoters["delta_pp"] <= -1.0:
        p_vals = promoters.get("values") or []
        prom_prov = {
            "primary_source": "exchange_shareholding_filing",
            "latest_period": period,
            "prior_period": prior_period,
            "latest_value_pct": _num(p_vals[0]) if len(p_vals) > 0 else None,
            "prior_value_pct": _num(p_vals[1]) if len(p_vals) > 1 else None,
            "delta_pp": promoters["delta_pp"],
            "comparable": bool(promoters["comparable"]),
            "source_retrieved_at": retrieved_at,
        }
        add("PROMOTER_STAKE_DOWN", promoters["comparable"], "promoter",
            f"Promoter holding changed {promoters['delta_pp']} pp versus the prior period.", "ownership", period,
            provenance=prom_prov)
    pledge = own.get("pledge") or {}
    if (pledge.get("delta_pp") or 0) > 0:
        pledge_prov = {
            "primary_source": "exchange_shareholding_filing",
            "latest_period": period,
            "prior_period": prior_period,
            "latest_value_pct": _num(pledge.get("value")),
            "prior_value_pct": None,
            "delta_pp": pledge["delta_pp"],
            "comparable": bool(pledge["comparable"]),
            "source_retrieved_at": retrieved_at,
        }
        add("PLEDGE_UP", pledge["comparable"], "pledge",
            f"Pledged share of holding rose {pledge['delta_pp']} pp versus the prior period.", "ownership", period,
            provenance=pledge_prov)
    for article in news if isinstance(news, list) else []:
        if not isinstance(article, dict):
            continue
        matched = _matches(_title(article))
        for tag, code in (("governance", "GOVERNANCE"), ("legal", "LEGAL")):
            if tag in matched:
                add(code, str(article.get("kind")).strip().lower() == "filing" or article.get("verified") is True, matched[tag], _title(article)[:120], "news",
                    article.get("published_at") or article.get("date"))
    return flags


SUMMARY_BUDGET = 1200


def _short(v, n):
    return None if v is None else str(v)[:n]


def investor_summary(earnings, ownership, news, flags):
    e, o = earnings or {}, ownership or {}
    latest = e.get("latest") or {}
    promoters = (o.get("series") or {}).get("promoters") or {}
    yoy = e.get("yoy") if isinstance(e.get("yoy"), dict) else {}
    out = {
        "earnings": {"state": _short(e.get("data_state"), 16), "period": _short(e.get("reporting_period_end"), 10),
                     "revenue_cr": _num(latest.get("revenue_cr")), "net_profit_cr": _num(latest.get("net_profit_cr")),
                     "yoy": {str(k)[:24]: _num(v) for k, v in yoy.items() if _num(v) is not None}},
        "ownership": {"available": bool(o.get("available", False)), "promoter_delta_pp": _num(promoters.get("delta_pp")),
                      "pledge": _num((o.get("pledge") or {}).get("value"))},
        "flags": [{"id": _short(f.get("id"), 24), "sev": str(f.get("severity"))[:4], "subject": _short(f.get("subject"), 24)}
                  for f in (flags if isinstance(flags, list) else []) if isinstance(f, dict)][:8],
        "news": [{"title": _title(a)[:60],
                  "tags": [str(t)[:20] for t in (a.get("tags", []) if isinstance(a.get("tags", []), list) else [])][:3]}
                 for a in (news if isinstance(news, list) else []) if isinstance(a, dict) and a.get("important")][:3],
    }
    while len(json.dumps(out)) > SUMMARY_BUDGET:  # drop least important items first, never crash
        if out["news"]:
            out["news"].pop()
        elif out["flags"]:
            out["flags"].pop()
        elif out["earnings"]["yoy"]:
            out["earnings"]["yoy"] = {}
        else:
            break
    return out
