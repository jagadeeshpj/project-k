---
name: market-data-engineering
description: Engineer reliable Indian equity market data pipelines, Upstox read-only integration, caching, normalization and data freshness validation.
---

# Market Data Engineering

- Use Upstox strictly for permitted read-only operations.
- Respect documented API limits, pagination and authentication requirements.
- Normalize symbols, exchange identifiers, timestamps and price units.
- Track source, retrieval time, exchange time and reporting period.
- Build reusable caching and incremental refresh.
- Detect stale candles, missing sessions, duplicate records and outliers.
- Distinguish unavailable data from zero values.
- Never silently replace missing data with fabricated prices.
- Track API failures, retries, quotas and provider health.
- Preserve raw source evidence for auditability.
