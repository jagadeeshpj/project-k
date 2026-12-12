import json

from backend.investor_gate import record_verdict


def seed_pass(store, symbol, candidate_id=None, issuer=None, verdict="PASS", reasons=(), age=0, now=None):
    """Record an investor-gate verdict as the (future) engine flow would; fresh PASS by default."""
    result = {"verdict": verdict, "data_state": "FRESH", "reasons": list(reasons), "flags": [], "warnings": []}
    with store.connect() as conn:
        stamp = int(now if now is not None else conn.execute("SELECT unixepoch('subsec')").fetchone()[0]) - age
        return record_verdict(conn, symbol=symbol, issuer=issuer, result=result, original_reviews={}, forced=None,
                              threshold_days=135, now=stamp, candidate_id=candidate_id)
