---
name: read-only-broker-integration
description: Maintain safe read-only broker integrations for NEXUS PRO, including Upstox authentication, market data and strict live-order prevention.
---

# Read-only Broker Integration

- Treat broker credentials and access tokens as secrets.
- Use only documented read-only endpoints and permissions.
- Never implement, expose or invoke live order placement, modification or cancellation.
- Inspect API routes, background jobs and frontend actions for execution paths.
- Do not assume hiding a button disables backend execution.
- Test that prohibited order endpoints are absent or blocked.
- Keep paper trading completely separate from broker connectivity.
- Log provider failures without exposing tokens or personal data.
- Fail closed when authorization or permission scope is uncertain.
