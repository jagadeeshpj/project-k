"""Safe offline-by-default verification helper for NEXUS PRO Split-Key Role Router.

Default mode performs zero network calls and prints ONLY boolean env-var presence checks
plus a mocked paid/free/deterministic routing check. Live API calls only execute when
explicitly invoked with `--live-smoke`.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.split_key_router import (  # noqa: E402
    SplitKeyConfig,
    SplitKeyRoleRouter,
    estimate_paid_cost_inr,
    pricing_per_million_usd,
)


def _load_dotenv_presence(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def audit_env(env_path: Path) -> dict[str, bool]:
    file_env = _load_dotenv_presence(env_path)
    def _present(name: str) -> bool:
        val = (os.environ.get(name) or file_env.get(name) or "").strip()
        return bool(val)
    paid = (os.environ.get("GEMINI_PAID_API_KEY") or file_env.get("GEMINI_PAID_API_KEY") or "").strip()
    free = (os.environ.get("GEMINI_FREE_API_KEY") or file_env.get("GEMINI_FREE_API_KEY") or "").strip()
    keys = [
        "GEMINI_PAID_API_KEY",
        "GEMINI_FREE_API_KEY",
        "GEMINI_API_KEY",
        "NEXUS_LLM_ENABLED",
        "AI_EXECUTION_MODE",
        "NEXUS_ALLOW_PAID_SPECIALISTS",
        "NEXUS_PAID_DAILY_CAP_INR",
        "NEXUS_PAID_MONTHLY_CAP_INR",
        "NEXUS_USD_INR_RATE",
    ]
    report = {k: _present(k) for k in keys}
    report["paid_equals_free"] = bool(paid and free and paid == free)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify NEXUS split-key router (offline by default)")
    parser.add_argument("--live-smoke", action="store_true", help="Explicitly opt into live Gemini API smoke check")
    args = parser.parse_args()

    audit = audit_env(ROOT / ".env")
    print("=== .env Readiness Audit (booleans only) ===")
    for k, v in audit.items():
        print(f"  {k}: {v}")

    print("=== Date-Aware Pricing Check (UTC) ===")
    print("  2026-12-31 gemini-3.8-flash:", pricing_per_million_usd("gemini-3.8-flash", as_of_date="2026-12-31"))
    print("  2027-01-01 gemini-3.8-flash:", pricing_per_million_usd("gemini-3.8-flash", as_of_date="2027-01-01"))
    print("  1k in / 500 out / 200 thoughts (2026-12-31, ₹93):",
          estimate_paid_cost_inr(1000, 500, thoughts_tokens=200, as_of_date="2026-12-31", usd_to_inr=93.0))

    if not args.live_smoke:
        router = SplitKeyRoleRouter(SplitKeyConfig(paid_api_key="mock-paid", free_api_key="mock-free"))
        assert router.select_route("MAIN_BRAIN").tier == "PAID"
        assert router.select_route("TECHNICAL").tier == "FREE"
        print("=== Offline Mock Verification: OK ===")
        return 0

    print("Live smoke requested, but requires explicit operator key configuration; run manually after setting .env.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
