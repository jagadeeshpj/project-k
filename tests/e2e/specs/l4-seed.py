"""Seed decision rows into a TEMP e2e database (argv[1]). Refuses data/nexus.db."""
import json
import sqlite3
import sys
import time
from pathlib import Path

db = Path(sys.argv[1]).resolve()
if db.name == "nexus.db":
    sys.exit("refusing the real database")
now = int(time.time())
roles = ["Momentum", "News", "Fundamental Research", "Quantitative", "Critical Review"]


def reports(votes, gate=None):
    out = [{"agent": r, "verdict": v, "score": 0, "rationale": f"{r} rationale for fixture", "source": "fixture evidence",
            "objections": ["Valuation stretched"] if v != "BUY" else []} for r, v in zip(roles, votes)]
    if gate:
        out[-1]["gate"] = gate
    return json.dumps(out)


c = sqlite3.connect(db, timeout=20)
c.execute("PRAGMA foreign_keys=OFF")
rows = [("RELIANCE", 71.5, "BUY", ["BUY"] * 5, {"verdict": "PASS", "reasons": []}, "2026-12-11T09:30:00Z"),
        ("INFY", 55.0, "HOLD", ["BUY", "BUY", "HOLD", "BUY", "BUY"], {"verdict": "HOLD", "reasons": ["Earnings data is stale"]}, "2026-12-11T09:40:00Z"),
        ("INFY", 52.0, "HOLD", ["BUY", "HOLD", "HOLD", "BUY", "BUY"], None, "2026-12-10T09:40:00Z"),
        ("TCS", 40.0, "REJECT", ["HOLD"] * 5, None, "2026-12-11T10:00:00Z"),
        ("WIPRO", 48.0, "WAIT", ["BUY", "BUY", "HOLD", "BUY", "BUY"], None, "2026-12-11T10:05:00Z")]
for sym, score, action, votes, gate, ts in rows:
    c.execute("INSERT INTO decisions(symbol,score,action,reports,created_at) VALUES (?,?,?,?,?)", (sym, score, action, reports(votes, gate), ts))
did = c.execute("SELECT id FROM decisions WHERE symbol='INFY' ORDER BY id DESC LIMIT 1").fetchone()[0]
c.execute("INSERT INTO opportunity_records(id,session_id,symbol,discovered,expires,strategy,state,reason,rating,evidence_links) VALUES (?,?,?,?,?,?,?,?,?,?)",
          ("cand-l4", "sess-l4", "INFY", now, now + 600, "verified-momentum", "REJECTED", "Investor gate: Earnings data is stale", 61.0,
           json.dumps([{"ref": "https://example.com/infy-results", "published_at": now - 3600}])))
c.execute("INSERT INTO research_decisions VALUES(?,?)", ("cand-l4", did))
c.execute("INSERT INTO investor_gate_verdicts(symbol,issuer,verdict,data_state,threshold_days,reporting_period_end,publication_at,reasons,flags,warnings,original_reviews,evaluated_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
          ("INFY", "INE009A01021", "HOLD", "STALE", 135, "2026-03-31", None, json.dumps(["Earnings data is stale"]),
           json.dumps([{"severity": "WARNING", "confirmed": False, "message": "Net profit is below the same quarter one year earlier.", "status": "OPEN", "code": "PROFIT_DOWN_YOY"}]),
           json.dumps(["Publication date not supplied"]), "{}", now - 300, now + 300))
c.execute("INSERT INTO investor_gate_verdicts(symbol,issuer,verdict,data_state,threshold_days,reasons,flags,warnings,original_reviews,evaluated_at,expires_at) VALUES ('RELIANCE','INE002A01018','PASS','FRESH',135,'[]','[]','[]','{}',?,?)", (now - 120, now + 480))
c.execute("INSERT INTO investor_gate_verdicts(symbol,issuer,verdict,data_state,threshold_days,reasons,flags,warnings,original_reviews,evaluated_at,expires_at) VALUES ('TCS','INE467B01029','INSUFFICIENT_DATA','MISSING',135,'[\"No earnings data\"]','[]','[]','{}',?,?)", (now - 60, now + 540))
c.execute("INSERT INTO intel_holds(issuer,reason,created_at) VALUES ('WIPRO','Unverified leak',?)", (now - 900,))
c.commit()
print("seeded")
