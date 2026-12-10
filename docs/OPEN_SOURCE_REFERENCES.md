# Open-source references

| Source at inspected commit | File and observed pattern | License and decision |
| --- | --- | --- |
| [OpenAlgo](https://github.com/marketcalls/openalgo/tree/ce5138277856e56ed91bf0bef3246ed8c0ed4e76) | `frontend/src/index.css` theme variables and Tailwind layers; `frontend/src/App.tsx` lazy routes and broker/auth state; `sandbox/execution_engine.py` separate background execution worker | `License.md` is AGPL-3.0. Architectural reference; no code imported. Broker and authorization behavior need independent validation. |
| [FreqUI](https://github.com/freqtrade/frequi/tree/7ce0e5227690784ec208fcc56a8477148f932896) | `src/components/ftbot/TradeList.vue` typed trade inputs, TanStack pagination and explicit empty states | `LICENSE` is GPL-3.0. Vue-specific; independent implementation. |
| [Dockview](https://github.com/dockview/dockview/tree/c25bde4f92f6c6dc14a9f6ab0b5443b916059525) | `packages/dockview-core/src/dockview/dockviewComponent.ts` imports serialized grid types, drop targets and panel locations | MIT per core package metadata. Layout reference; package not installed. |
| [Lightweight Charts](https://github.com/tradingview/lightweight-charts/tree/0bad38a070220e6315aa779bb80483fe97cf6d1b) | `src/api/chart-api.ts` widget, series and data layer; `src/api/time-scale-api.ts` separate time axis and visible range | Apache-2.0 and `NOTICE`; npm 5.3.0, pinned with lockfile. Browser runtime only, loaded locally, with attribution. No data-provider or trade access. |
| [TradingAgents](https://github.com/TauricResearch/TradingAgents/tree/647ae8b7dde9571767a466cae08fe4290ef58f22) | Repository tree and license inspected; the guessed historical graph path returned 404 | Apache-2.0. No code reused; orchestration review remains open. |

[Upstox's official documentation](https://upstox.com/developer/api-documentation/) was located. No entitlement, credential, feed, sandbox or compliance verification has been completed. Remaining repositories and downstream compatibility are outstanding; the sources listed above are the verified subset.
