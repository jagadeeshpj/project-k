# UI research

OpenAlgo separates application routing, account/broker state and shared theme variables. Nexus uses a compact utility header, fixed market context and dedicated design tokens. FreqUI's trade-list source separates column concerns from trading state and has explicit empty-state copy. Nexus adopts the same interaction principle in independent code. Dockview separates split-layout state from content; full docking and serialized panel trees are deferred.

Lightweight Charts provides an interactive canvas, independent time axis, incremental series APIs and crosshair state. Use it as a pinned local dependency with upstream attribution. Keep terminal styling and price provenance controlled by Nexus.

Commit-pinned evidence and review scope are recorded in [Open-source references](OPEN_SOURCE_REFERENCES.md). Source inspection informed the design. Comparative upstream screenshot inspection is pending.
