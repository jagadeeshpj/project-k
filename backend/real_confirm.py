"""Per-order confirmation: a one-time token bound to the sha256 of the canonical order preview.
Stored hashed in settings (key real_confirm:<sha256(token)>), TTL 60 s, burned on any consume attempt."""
import hashlib
import json
import secrets
import time

from backend.lifecycle import paise

TTL_SECONDS = 60
PREFIX = "real_confirm:"


def digest(preview: dict) -> str:
    canonical = {"symbol": str(preview["symbol"]).strip().upper(), "side": preview["side"], "qty": int(preview["qty"]),
                 "price_paise": paise(preview["price"]), "plan_id": preview.get("plan_id")}
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _key(token: str) -> str:
    return PREFIX + hashlib.sha256(token.encode()).hexdigest()


def issue(conn, preview: dict, *, now=None) -> dict:
    now = int(time.time() if now is None else now)
    conn.execute("DELETE FROM settings WHERE key LIKE ? AND CAST(json_extract(value,'$.expires_at') AS INTEGER) < ?",
                 (PREFIX + "%", now))
    token, d = secrets.token_urlsafe(32), digest(preview)
    conn.execute("INSERT INTO settings(key,value) VALUES (?,?)", (_key(token), json.dumps({"digest": d, "expires_at": now + TTL_SECONDS})))
    return {"token": token, "expires_at": now + TTL_SECONDS, "digest": d}


def consume(conn, token, preview: dict, *, now=None) -> bool:
    if not isinstance(token, str) or not token:
        return False
    # DELETE ... RETURNING is one atomic statement: two racing consumers cannot both get the row
    row = conn.execute("DELETE FROM settings WHERE key=? RETURNING value", (_key(token),)).fetchone()
    conn.commit()
    if not row:
        return False
    stored = json.loads(row[0])
    try:
        want = digest(preview)
    except (KeyError, ValueError, TypeError, ArithmeticError):
        return False
    return int(time.time() if now is None else now) <= stored["expires_at"] and secrets.compare_digest(stored["digest"], want)
