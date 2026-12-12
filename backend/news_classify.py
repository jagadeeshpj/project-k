"""Deterministic news classification: source class, R3 categories, stance, risk topics, sanitising.

No AI, no network. News text is untrusted: sanitize() output is inert data only.
"""
import html
import re
import unicodedata
from bisect import bisect_left, bisect_right

from backend.intelligence import SUSPECT
from backend.intelligence_sources import angle
from backend.investor_analysis import _REVERSAL, _link_end, _neg_before

OFFICIAL = ("exchange_filing", "regulatory", "company_disclosure")
ALLEGATION = re.compile(r"\b(?:alleged(?:ly)?|allegations?|whistle-?blower|accused of|accuses|accusing)\b", re.I)
RUMOUR = re.compile(r"\b(?:sources? say|according to sources|buzz|speculat\w+|market talk)\b", re.I)

CATEGORY_PATTERNS = [
    ("contracts", r"\b(?:bags?|wins?|secures?|receives?|lands?) (?:an? )?(?:\w+ ){0,2}(?:orders?|contracts?)\b|order (?:win|worth|book)|letter of award|contract award"),
    ("expansion", r"capacity expansion|\bexpan(?:ds|sion)\b|new (?:plant|facility|factory)|commissions? .*plant|raises guidance"),
    ("acquisition", r"\bacquir\w+|\bacquisitions?\b|\bmerger\b|\bmerges?\b|\btakeover\b|\bbuys? (?:a )?stake\b"),
    ("results", r"\bq[1-4]\b.*\b(?:results?|profit|earnings)\b|\b(?:quarterly|financial|annual) results\b|\bnet profit\b|\bearnings\b"),
    ("earnings_surprise", r"\b(?:beats?|misses?|missed|tops?|surpass\w*)\b.{0,30}\b(?:estimates?|expectations?|forecasts?)\b|\b(?:above|below) (?:estimates|expectations)\b|profit (?:beat|miss)"),
    ("insider", r"\binsider (?:buying|selling|trading)|\bdirectors? (?:buys?|sells?|bought|sold)\b|\bsubstantial acquisition\b|\bsast\b"),
    ("institutional", r"\b(?:fiis?|diis?|fpis?|mutual funds?|institutional investors?)\b.{0,30}\b(?:stake|holding|buys?|sells?|raises?|cuts?|increases?|trims?)\b|\bstake in\b.{0,40}\b(?:fii|dii|mutual fund)"),
    ("promoter", r"\bpromoters?\b.{0,40}\b(?:pledge\w*|stake|holding|buys?|sells?|sold|bought)\b|\bpledge\w*\b"),
    ("deals", r"\b(?:bulk|block) deals?\b"),
    ("rating", r"\b(?:rating|rated)\b|\b(?:upgrades?|downgrades?)\b|\b(?:crisil|icra|care ratings|moody'?s|fitch)\b"),
    ("patent", r"\bpatents?\b|\busfda\b|\bdcgi\b|regulatory approval|receives? approval|\bapproval for\b"),
    ("governance", r"auditor|forensic audit|whistle-?blower|related.party|board reshuffle|\bresigns?\b|\bresignation\b|corporate governance"),
    ("legal", r"\bsebi\b|\bprobe\b|\binvestigat\w+|show.cause|\bpenalt\w+|\bcourt\b|\bnclt\b|\blawsuit\b|\blitigation\b|\bed raid"),
    ("sector", r"\bsector\b|\bindustry\b|\bpolicy\b|\bgovernment (?:approves?|announces?)\b|\bsubsid\w+|\bduty\b"),
    ("macro", r"\brbi\b|\brepo rate\b|\binflation\b|\bgdp\b|\bfed\b|\binterest rates?\b|\bcpi\b|\bbudget\b"),
]
_CATEGORY_RE = [(c, re.compile(p, re.I)) for c, p in CATEGORY_PATTERNS]

RISK_KEYWORDS = {  # priority order
    "fraud": ("fraud", "siphon", "embezzl", "money laundering"),
    "insolvency": ("insolven", "bankruptcy", "bankrupt", "winding up", "nclt admits"),
    "auditor_resignation": ("auditor resign", "auditors resign", "auditor quits"),
    "accounting_irregularity": ("accounting irregularit", "restate", "misstate", "forensic audit", "accounting lapse"),
    "regulatory_investigation": ("investigation", "probe", "show cause", "search and seizure", "sfio", "enforcement directorate"),
}
# a dismissal/denial verb earlier in the same clause discounts the keyword ("SEBI dismisses probe", "denies fraud")
_DISCOUNT = re.compile(r"\b(?:denie[sd]|denying|deny|dismiss\w*|dispos\w*|quash\w*|withdr[ae]\w*|clears?|cleared|exonerat\w+|refutes?|rebuts?|closes?|closed)\b")
_CLAUSE_BREAK = re.compile(r"[,;:.!?]|\band\b|\bbut\b|\bwhile\b|\bas\b")


def sanitize(text, limit):
    if not isinstance(text, str):
        return ""
    text = html.unescape(re.sub(r"<[^>]*>", " ", text))
    text = re.sub(r"<[^>]*>", " ", text)  # entity-encoded markup is decoded once, then stripped again
    out = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat == "Cf":
            continue
        out.append(" " if cat in ("Cc", "Zs", "Zl", "Zp") else ch)
    text = re.sub(r"[<>]", "", "".join(out))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def item_class(source_class, title):
    if source_class in OFFICIAL:
        return source_class
    if source_class != "credible_media":
        raise ValueError(f"unknown source class: {source_class!r}")
    if SUSPECT.search(title) or RUMOUR.search(title):
        return "rumour"
    if ALLEGATION.search(title):
        return "unverified_allegation"
    return "credible_media"


def categories(title):
    return [c for c, rx in _CATEGORY_RE if rx.search(title)]


def stance(title):
    kind, positive, negative = angle(title)
    return kind, positive or negative or "no directional keyword in headline"


def risk_topic(title):
    """First risk topic with a non-negated, non-dismissed keyword. Negation follows investor_analysis:
    'and' does not carry negation, so 'no fraud and auditor resigns' still flags the auditor."""
    text = title.casefold()
    toks = [(m.start(), m.end(), m.group()) for m in re.finditer(r"[a-z0-9]+", text)]
    starts = [t[0] for t in toks]
    reversed_ = _REVERSAL.search(text) is not None
    by_end, neg, occs = {}, {}, {}
    for topic, kws in RISK_KEYWORDS.items():
        for k in kws:
            for m in re.finditer(r"\b" + re.escape(k), text):
                occs.setdefault(topic, []).append((bisect_left(starts, m.start()), _link_end(toks, starts, m.end()), m.start()))
    for s, e, _ in sorted({o for v in occs.values() for o in v}):
        if s not in neg:
            neg[s] = not reversed_ and _neg_before(text, toks, by_end, neg, s)
        if e >= 0:
            by_end.setdefault(e, []).append(s)

    def dismissed(pos):
        clause = _CLAUSE_BREAK.split(text[:pos])[-1]
        return _DISCOUNT.search(clause) is not None

    for topic in RISK_KEYWORDS:
        if any(not neg[s] and not dismissed(pos) for s, _, pos in occs.get(topic, ())):
            return topic
    return None
