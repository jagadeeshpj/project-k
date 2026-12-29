---
name: release-validation-regression
description: Validate NEXUS PRO changes with backend tests, frontend tests, Playwright, security checks and release-readiness gates.
---

# Release Validation

- Inspect existing architecture and tests before changing code.
- Run targeted tests and the full relevant regression suite.
- Validate FastAPI routes and response contracts.
- Test SQLite migrations, transaction integrity and recovery.
- Use Playwright for critical user journeys and responsive layouts.
- Test missing, stale, invalid and contradictory market data.
- Test Risk Guardian rejection and approval boundaries.
- Verify that live broker execution remains impossible.
- Check browser console errors and failed network requests.
- Never claim a test passed unless it was actually executed.
- Report passed, failed, skipped and untested cases separately.
- Do not release with unresolved critical security or accounting defects.
