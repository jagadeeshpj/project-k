"""Map a news item to listed issuers. Pure functions, no I/O."""
import re
from dataclasses import dataclass, field

_SUFFIX = {"limited", "ltd", "private", "pvt", "inc", "corp", "corporation", "company", "co"}
_DESCRIPTIVE_SUFFIX = {
    "industries", "industry", "services", "technologies", "technology", "systems",
    "solutions", "enterprises", "holdings", "ventures", "products", "chemicals",
    "chemical", "pharma", "pharmaceuticals", "steel", "power", "finance", "capital",
    "motors", "infra", "infrastructure", "projects", "india", "ocean", "global",
}
_BSE_TITLE_CODE = re.compile(r"\((\d{6})\)")
# Single-word names/tickers that are ordinary English; never match on these alone.
STOPLIST = frozenset("""india indian bank banks power global national united first new star life general gold steel energy
industries finance capital motors eternal apollo bharat world group sun page man time select max key take
value core care best safe next fast open real plus more""".split())
_TICKER_TOKENS = re.compile(r"[A-Z0-9](?:[A-Z0-9&\-]*[A-Z0-9])?")
_NEXT_CAP_WORD = re.compile(r"[ \t]+[A-Z][a-z]")
# 3-letter symbols that collide with exchange/market/common acronyms even alongside other issuers.
_SHORT_TICKER_SKIP = frozenset({"BSE", "NSE", "ESG", "ADD", "OIL", "IPO", "ETF", "FII", "DII", "GDP", "GST", "RBI", "CPI"})


def _norm(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9]+", " ", text.lower().replace("&", " and ")).split()


def _stem(name: str) -> tuple[str, ...]:
    tokens = _norm(name)
    while len(tokens) > 1 and tokens[-1] in _SUFFIX:
        tokens.pop()
    return tuple(tokens)


def _stem_variants(name: str) -> list[tuple[str, ...]]:
    full = _stem(name)
    if not full:
        return []
    variants = [full]
    trimmed = list(full)
    while len(trimmed) > 2 and trimmed[-1] in _DESCRIPTIVE_SUFFIX:
        trimmed.pop()
        if len(trimmed) >= 2:
            v = tuple(trimmed)
            if v not in variants:
                variants.append(v)
    return variants


@dataclass
class MatchIndex:
    issuers: dict = field(default_factory=dict)   # isin -> (symbol, exchange)
    stems: dict = field(default_factory=dict)     # first token -> [(tokens, isin)]
    tickers: dict = field(default_factory=dict)   # TICKER -> {isin}
    bse: dict = field(default_factory=dict)       # scrip code -> isin


def build_index(listings: dict) -> MatchIndex:
    """listings: symbol -> row. Accepts the curated shape (name, isin, exchange, bse_code?) and the
    raw Upstox master row (instrument_key 'NSE_EQ|ISIN', trading_symbol, segment, exchange_token)."""
    idx = MatchIndex()
    for symbol, row in listings.items():
        key = str(row.get("instrument_key") or "")
        isin = row.get("isin") or key.partition("|")[2]
        if not isin:
            continue  # cannot apply issuer-wide rules without an ISIN
        exchange = row.get("exchange") or (key.partition("_")[0] if key else ("BSE" if symbol.startswith("BSE:") else "NSE"))
        code = row.get("bse_code") or (row.get("exchange_token") if exchange == "BSE" else None)
        known = idx.issuers.get(isin)
        if known is None or (known[1] != "NSE" and exchange == "NSE"):
            idx.issuers[isin] = (symbol, exchange)
        if code:
            idx.bse[str(code)] = isin
        ticker = str(row.get("trading_symbol") or symbol.removeprefix("BSE:")).upper()
        if ticker.lower() not in STOPLIST:
            idx.tickers.setdefault(ticker, set()).add(isin)
        for stem in _stem_variants(str(row.get("name") or "")):
            if stem and not (len(stem) == 1 and (stem[0] in STOPLIST or len(stem[0]) < 3)):
                entry = (stem, isin)
                bucket = idx.stems.setdefault(stem[0], [])
                if entry not in bucket:
                    bucket.append(entry)
    return idx


def match(index: MatchIndex, title: str, extra: dict) -> list[tuple[str, str]]:
    tokens = _norm(title)
    spans = []  # (start, end, isin) for name matches
    for i, tok in enumerate(tokens):
        for stem, isin in index.stems.get(tok, ()):
            if tuple(tokens[i:i + len(stem)]) == stem:
                spans.append((i, i + len(stem), isin))
    # a name inside a longer matched name ("Bank of India" in "State Bank of India") is not its own hit
    spans = [s for s in spans if not any(o[2] != s[2] and o[0] <= s[0] and s[1] <= o[1] and (o[1] - o[0]) > (s[1] - s[0])
                                         for o in spans)]
    found = {s[2] for s in spans}
    short_hits = []
    for m in _TICKER_TOKENS.finditer(title):
        ticker = m.group(0)
        isins = index.tickers.get(ticker, ())
        for isin in isins:
            if len(ticker) >= 4 or isin in found:
                found.add(isin)
        if len(ticker) == 3 and len(isins) == 1 and ticker not in _SHORT_TICKER_SKIP:
            short_hits.append((m, next(iter(isins))))
    code = (extra or {}).get("scrip_code")
    if code is not None and str(code) in index.bse:
        found.add(index.bse[str(code)])
    else:
        for m in _BSE_TITLE_CODE.findall(title):
            if m in index.bse:
                found.add(index.bse[m])
    # Allow an unambiguous 3-letter ticker (e.g. TCS, HAL, M&M, PNB) only when another issuer
    # is already matched and it is neither inside a longer name span nor prefixing a capitalized name.
    if found and short_hits:
        for m, isin in short_hits:
            if isin in found or _NEXT_CAP_WORD.match(title, m.end()):
                continue
            if not any(other != isin for other in found):
                continue
            tok_idx = len(_norm(title[:m.start()]))
            if any(o[2] != isin and o[0] <= tok_idx < o[1] for o in spans):
                continue
            found.add(isin)
    return [(index.issuers[i][0], i) for i in sorted(found, key=lambda i: index.issuers[i][0])]
