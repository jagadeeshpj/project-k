# Feature-preservation matrix: project-k (NEXUS PRO)

Final build: `shortlist/integration` at 3c8f153. Pre-redesign base: **5babaa4** (`git merge-base HEAD feature/investor-analysis-stage1`).
Note: `44d5f87^1` (f5e4a7e, the `preview` branch) is not a usable base. It already contains the redesigned `ws/*` UI, so the true base is 5babaa4.

## Summary
| Status | Rows |
|---|---|
| PRESERVED | 87 |
| CHANGED | 14 |
| NEW | 49 |
| MISSING | 0 |
| UNTESTED | 7 |
| Total | 157 |

UNTESTED (the feature exists, no test calls it): paper cost settings (`/api/paper-costs`), intelligence manual refresh, `/api/system` payload, discovery policy/focus routes, engine config route, AI router test/reset routes, decision/fill detail routes.
MISSING: none.

## Method and limits
- Base features come from `docs/MASTER_SPECIFICATION_1206.md`, `docs/ARCHITECTURE.md`, `docs/INVESTOR_ANALYSIS.md`, the redesign `FEATURE_PRESERVATION_MATRIX.md` (F01-F70, B01-B12), the 114 base routes and the base `backend/static` modules.
- Structural checks run on 3c8f153:
  - Of the 114 route decorators at 5babaa4, none is missing now (`method + path`). The final build has 132; 18 are new.
  - All 600 `id="..."` values in the base `index.html` still exist. All 24 base `backend/static/*` files still exist.
  - Old hashes still resolve; `redesign-routes.spec.mjs` checks 31 of them.
- Evidence = a test that exists and was found by grep. Only `test_api.py`, `test_tracking.py` and `test_guardian_routes.py` were run (16 passed). Nothing else was executed here, including the e2e specs.
- Test IDs are `file::test` (pytest, in `tests/`). e2e specs are in `tests/e2e/specs/*.spec.mjs`. The older `tests/*.e2e.mjs` files are named with the workflow they run.
- `security_hardening::test_route_walk_rejects_foreign_host` walks every route. It proves a route is mounted, not that it works, so it is never used as the only evidence.
- Status meanings:
  - PRESERVED: same behaviour, and the legacy module or classic view is still present.
  - CHANGED: behaviour or location changed on purpose.
  - NEW: did not exist at the base.
  - MISSING: removed.
  - UNTESTED: it exists, but no test exercises it at route or function level.

## 1. Trading / paper execution
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Paper order, fill, idempotent request id | `POST /api/orders` (app.py); ticket in `ws/terminal-x.js` and legacy `terminal.js` | `test_api::test_fill_roundtrip_and_idempotency`; `terminal.e2e.mjs` (ticket "Paper fill") | PRESERVED |
| No oversell under concurrency | core order path | `test_api::test_concurrent_sell_cannot_oversell` | PRESERVED |
| Risk engine caps, invalid quote | engine risk checks | `test_api::test_risk_engine_blocks_over_cap_and_invalid_quote` | PRESERVED |
| Order id required outside fixture mode | `POST /api/orders` | `test_security_hardening::test_order_requires_request_id_outside_fixture` | PRESERVED |
| Cost estimate before order | `POST /api/orders/estimate` (app.py:498) | `test_cash_equity_costs::test_fees_agree_with_sampled_upstox_account_estimator` (fee maths); the route is called by `terminal.js:1150` in the `terminal.e2e.mjs` ticket flow | PRESERVED |
| Paper cost settings | `GET/PUT /api/paper-costs` (app.py:513) | none found. Only `p0_fixes` monkeypatches `precheck_paper_costs` | UNTESTED |
| Fees, STT, DP charges, settlement | `cash_equity_costs.py` | `test_cash_equity_costs::test_dated_fees_partial_orders_and_settlement_stt`; `::test_account_plan_and_dp_accrual_stay_in_paper_ledger` | PRESERVED |
| Long-only cash equity, configurable cut-offs | engine | `test_p0_fixes::test_task9_long_only_cash_equity_and_configurable_cutoffs` | PRESERVED |
| Managed sizing (exact risk, settlement) | engine/trade plan | `test_workstation_features::test_managed_sizing_records_exact_risk_and_settlement` | PRESERVED |
| Trade-plan validation + checklist token | `POST /api/paper/validate-trade-plan` | `test_workstation_features::test_checklist_token_matches_one_order_and_rechecks_compliance` | PRESERVED |
| Setup score (7 conditions) | `POST /api/scanner/setup-score` | `test_setup_score::test_seven_conditions_can_reach_exact_threshold_without_optional_coverage` | PRESERVED |
| Trend alignment (closed bars) | `GET /api/scanner/trend-alignment` | `test_workstation_features::test_trend_timeframes_use_closed_bars`; `test_trend_alignment_unavailable::test_trend_alignment_in_fixture_mode_is_honest_not_a_500` | PRESERVED |
| Candles, aggregation, provenance | `GET /api/candles/{symbol}` | `test_api::test_aggregate_candles_and_provenance`; `test_cash_equity_costs::test_replay_ignores_future_bars_outside_its_authorized_window` | PRESERVED |
| Chart markers and candle cache stats | `/api/candles/{symbol}/markers`, `/api/candles/cache-stats` | `test_workstation_features::test_journal_performance_stress_and_venue_markers`; `::test_completed_candle_ranges_fetch_only_missing_dates` | PRESERVED |
| Live WebSocket stream | `WS /api/stream` | `test_api::test_stream_delivers_real_snapshot`; `test_security_hardening::test_websocket_origin_checked` | PRESERVED |
| Rotation (sell then buy with net proceeds) | `backend/rotation.py`, `/api/portfolio/rotations/{id}/cancel` | `test_rotation::test_rotation_spends_only_confirmed_net_proceeds`; `test_investor_gate_execution::test_rotation_cancel_never_gated` | PRESERVED |
| Backtest (next-bar fills, no paper account effect) | `POST /api/backtests` | `test_api::test_backtest_fills_next_bar_without_touching_paper_account`; `test_cash_equity_costs::test_backtest_uses_next_open_and_counts_costs_once` | PRESERVED |
| Walk-forward validation | `backend/walkforward.py`, `/api/strategies/walk-forward` | `test_workstation_activity::test_walk_forward_fixed_holdout_and_applied_fees`; `l7-forecast` (walk-forward panel) | PRESERVED |
| Stress test, journal export, performance mirror | `/api/portfolio/stress-test`, `/journal/export`, `/performance-mirror` | `test_workstation_features::test_journal_performance_stress_and_venue_markers`; `::test_stress_scenarios_only_move_eligible_marks_and_preserve_cash` | PRESERVED |
| Live execution stays hard-disabled (paper only) | `PAPER` chip, execution controls | `redesign-safety` ("live execution stays hard-disabled") | PRESERVED |
| Manual BUY with no investor verdict | `POST /api/orders` + ticket reason | `test_investor_gate_execution::test_manual_buy_no_verdict_blocked`; `redesign-safety` and `l8-terminal` (exact refusal text); `terminal.e2e.mjs` ("No investor analysis on record") | CHANGED (approved redesign decision: blocked, not allowed) |
| Executable-quote freshness (illiquid or stale quote) | engine | `test_p0_fixes::test_task1_illiquid_freshly_fetched_quotes_never_count_as_fresh_or_executable`; `test_discovery_buddy::test_stale_snapshot_fails_entry_before_any_provider_call` | PRESERVED |

## 2. Five specialist reviews and investor gates
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Five specialists + consensus, blocking objection | `engine.py` `ROLES` (Momentum, News, ...) | `test_upstox_engine::test_consensus_and_blocking_objection`; `test_api::test_consensus_rejects_missing_evidence_and_persists_reports`; `test_ai_router_chart::test_all_five_independent_specialists_use_authorized_cloud_when_ollama_is_down` | PRESERVED |
| Specialists fail closed on timeout, unavailable, invalid output | engine | `test_upstox_engine::test_agent_fails_closed_on_timeout_unavailable_and_invalid_output` | PRESERVED |
| One slow role cannot starve the others | engine | `test_p0_fixes::test_one_slow_role_cannot_spend_other_specialists_first_attempts` | PRESERVED |
| News specialist (now sees verified headlines and filings) | `engine.py` News role, `news_*` | `test_news_engine::test_headlines_make_news_role_runnable`; `::test_unverified_positive_cannot_approve`; `test_upstox_engine::test_missing_news_runs_other_specialists_and_cannot_approve_entry` | CHANGED (intended news work) |
| Deterministic investor analysis (quarter freshness, ownership, flags) | `investor_analysis.py`, `GET /api/investor-analysis/{symbol}` | `test_investor_analysis::test_fresh_quarter`; `::test_ownership_adjacent_quarters_critical`; `test_investor_routes::test_route_returns_latest_gate` | PRESERVED |
| Investor evidence bundle (cloud-safe projection) | investor_gate / engine | `test_investor_evidence::test_cloud_bundle_drops_free_text_in_earnings_and_ownership`; `::test_approve_citing_only_ownership_rejected` | PRESERVED |
| Gate fails closed (stale, missing, malformed) | `investor_gate.py` | `test_investor_gate::test_gate_stale_holds_and_names_statement`; `::test_unknown_severity_fails_closed_even_with_valid_review`; `test_security_hardening::test_gate_fails_closed_without_issuer_for_autonomous` | PRESERVED |
| AI cannot clear a critical flag | `investor_gate.py` | `test_investor_gate::test_confirmed_critical_resolved_by_ai_still_holds`; `test_investor_gate_flow::test_llm_approve_despite_failed_gate` | PRESERVED |
| Issuer-wide hold across NSE and BSE | gate | `test_investor_gate_execution::test_failed_verdict_blocks_other_venue_same_issuer`; `::test_venue_pass_does_not_override_other_venue_hold` | PRESERVED |
| Autonomous BUY needs a fresh matching PASS | engine commit path | `test_investor_gate_execution::test_autonomous_buy_requires_fresh_pass`; `::test_engine_commit_path_rejects_stale_or_foreign_pass` | PRESERVED |
| Protective and manual SELL are never gated | engine | `test_investor_gate_execution::test_protective_sell_never_gated`; `::test_manual_sell_never_gated` | PRESERVED |
| Gate stale-days setting (30 to 365) | `GET/PUT /api/investor-gate/settings` | `test_investor_routes::test_gate_settings_put_validates`; `test_investor_gate::test_settings_default_and_bounds` | PRESERVED |
| Gate schema migration with backup | DB schema 15 | `test_investor_gate::test_schema_15_migration_with_backup` | PRESERVED |
| Compliance holds, corporate intelligence | `intelligence*.py`, `/api/intelligence/holds`, `/events`, `/references`, `/settings` | `test_intelligence::test_quarantine_excludes_content_and_blocks_automated_entry`; `::test_intelligence_routes_persist_settings_review_and_apply_local_origin` | PRESERVED |
| Intelligence manual refresh | `POST /api/intelligence/refresh` | none found at route level. Only `test_holdings` and `test_workstation_features` mention "refresh" for other endpoints | UNTESTED |
| Decision Centre gate and holds read model | `decision_routes.py` (`/api/decision-centre/*`), `ws/gate-panel.js`, `ws/decisions.js` | `test_decision_routes::test_list_gate_and_holds`; `l4-decisions` (gate panel states) | NEW |
| News risk gate (critical news blocks BUY issuer-wide) | `news_risk.py` | `test_news_risk::test_gate_blocks_buy_issuer_wide_nse_and_bse` | NEW |

## 3. Emergency Stop and protective exits
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Emergency Stop blocks orders, records transition | `POST /api/emergency-stop`; Shell button | `test_api::test_emergency_stop_blocks_orders_and_records_transition`; `test_p0_fixes::test_emergency_stop_halts_autonomous_enqueue` | PRESERVED |
| Emergency Stop always visible and sticky | Shell (`ws/shell.js`); legacy `#live-stop` kept | `l8-terminal` ("Emergency stays in view after scrolling"); `redesign-safety` ("PAPER MODE + Emergency Stop visible on #...") | CHANGED (moved to Shell, always in view) |
| Emergency Stop reaches the new workers | `shortlist_*`, `news_worker` | `test_shortlist_engine_hint::test_hint_ignored_under_emergency_stop`; `test_shortlist_pipeline::test_emergency_stop_only_positions`; `test_shortlist_research::test_emergency_stop_dispatches_nothing`; `test_news_worker::test_news_research_refused_under_emergency_stop` | NEW |
| Protective exits run with entries paused, bid fallback | engine | `test_p0_fixes::test_protection_uses_verified_bid_fallback_while_new_entries_paused`; `test_upstox_engine::test_automatic_paper_entry_duplicate_and_protective_exit_while_paused` | PRESERVED |
| Atomic protection after ask-depth and net-cost gate | engine | `test_phase_two::test_ask_depth_and_net_cost_gate_precede_atomic_protection` | PRESERVED |
| Protective exit has priority in rotation | `rotation.py` | `test_rotation::test_reservation_is_idempotent_and_protective_exit_has_priority` | PRESERVED |
| Wind-down cannot reclassify or sell delivery holdings | lifecycle/engine | `test_cash_equity_costs::test_automatic_winddown_cannot_reclassify_or_sell_delivery`; `test_lifecycle::test_stale_lease_and_winddown_block_new_entries` | PRESERVED |
| Intraday entry and square-off windows | engine | `test_phase_two::test_intraday_entry_and_squareoff_are_distinct_ist_windows` | PRESERVED |
| Protective SELL allowed while a critical news risk is open | gate | `test_news_risk::test_gate_allows_protective_sell_with_open_critical` | NEW |
| Pause new entries (distinct from Emergency Stop) | session pause, MC and Shell | `l2-mission` ("pause -> resume -> two-step stop"); `terminal.e2e.mjs` (`data-session-action="pause"`) | PRESERVED |

## 4. Sessions
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Session start, pause, resume, extend, end | `/api/sessions` (`session_routes.py`); classic `#session` + `sessions.js` | `terminal.e2e.mjs` (session flow: IDLE, ACTIVE, PAUSED, extend +1800, READY); `test_lifecycle::test_authorization_wind_down_and_daily_losses_survive_multiple_sessions` | PRESERVED |
| Session controls in the new shell (chip, Mission Control actions) | `ws/shell.js`, `ws/mission.js` | `l2-mission` (session + research appear as real activity; backend refusal text verbatim); `l1-shell` | CHANGED (relocated) |
| Session lease, restart recovery | lifecycle | `test_lifecycle::test_stale_lease_and_winddown_block_new_entries`; `test_independent_research::test_independent_research_controls_survive_trading_end_and_restart` | PRESERVED |
| Session reports and exports (CSV/JSON) | `/api/workstation/report/{id}`, Lab > Reports | `test_workstation_activity` (`session_report` assertions); `terminal.e2e.mjs` (session exports); `l9-lab` | CHANGED (Lab > Reports) |
| Session workers idle with no write lock | workers | `test_idle_workers::test_session_worker_idle_takes_no_write_lock` | PRESERVED |
| Recovery: backup, verify, prepare | `/api/recovery`, `/backup`, `/prepare`, `/verify/{name}`, `/settings` | `test_lifecycle::test_backup_checksum_low_space_and_exclusive_ownership`; `::test_shutdown_stays_blocked_for_positions_then_verifies_backup`; `terminal.e2e.mjs` ("Verified isolated copy") | PRESERVED |
| Pre-migration backups survive retention | backup retention | `test_security_hardening::test_pre_backups_survive_retention` | CHANGED (security branch) |
| Agent memory search | `GET /api/memory` | `test_lifecycle::test_memory_search_and_cached_evidence_survive_restart` (function level) | PRESERVED |
| AI usage and requests | `GET /api/usage` | `terminal.e2e.mjs` (`#usage-results`); `test_lifecycle::test_budget_blocks_unconfirmed_cloud_and_preserves_calls` | PRESERVED |
| System status and audit | `GET /api/system`, `#system` | `workspace-navigation.e2e.mjs` loads `#system` with no "Workspace unavailable". No test asserts on the payload | UNTESTED |

## 5. Discovery and research
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Market board and ranking beyond subscription cap | `market_board.py`, `/api/opportunities`, Radar | `test_market_board::test_board_ranks_beyond_subscription_count_and_tracks_real_ai_completion`; `test_discovery_buddy::test_discovery_beyond_subscription_cap_resume_rank_and_new_listings`; `l3-radar` | PRESERVED |
| Stale observations cannot join the preliminary rank | market board | `test_market_board::test_stale_observations_cannot_join_preliminary_rank` | PRESERVED |
| Approved opportunities need 5 distinct votes | market board | `test_market_board::test_approved_opportunities_require_five_distinct_votes_fresh_validation_and_composite_order` | PRESERVED |
| Catalogue search (exchange, ISIN, alias) | global search | `test_market_board::test_catalog_search_supports_exchange_name_isin_and_official_alias`; `test_discovery_buddy::test_discovery_search_disambiguates_and_preserves_listing_symbols` | PRESERVED |
| Discovery coverage and policy | `discovery_policy.py` (`PUT /api/discovery/policy`, `POST /focus`) | `test_discovery_buddy::test_discovery_beyond_subscription_cap_resume_rank_and_new_listings` (uses `coverage`). No test calls `/policy` or `/focus` | UNTESTED |
| Independent research runs (focus, cancel, restart) | `research.py`, `/api/research/sessions/*` | `test_independent_research::test_focused_job_can_run_and_cancel_during_broad_screen`; `research-operations.e2e.mjs` | PRESERVED |
| Research budgets and router permission | research | `test_independent_research::test_research_paid_candidates_require_router_permission_and_explicit_caps` | PRESERVED |
| Exchange archive (UDiFF) import and ranking | `exchange_archive.py` (`/api/research/exchange-archive/ranking`) | `test_performance_engine::test_exchange_file_idempotency_and_future_rejection`; `::test_archive_requires_continuity_for_research`. The ranking route itself has no test | PRESERVED |
| Sector overview | `GET /api/scanner/sector-summary` (+ refresh) | `test_workstation_features::test_sector_summary_uses_only_verified_classifications_and_live_quotes` | PRESERVED |
| Company panel | `GET /api/opportunities/company/{symbol}` (`market_board.py:289`) | `l6-research` (overview real data, provenance tags). No pytest for the route | PRESERVED |
| Financials and earnings scenario | `/api/investment/financials/{symbol}`, `/earnings-scenario` | `test_investment::test_financials_respect_matching_periods_and_unavailable_values`; `::test_valuation_requires_assumptions_and_keeps_price_return_separate` | PRESERVED |
| IPO discovery (read-only, alerts) | `/api/investment/ipos` | `test_investment::test_ipo_is_read_only_and_reuses_timestamped_snapshot`; `::test_automatic_ipo_discovery_persists_stage_counts_and_deduplicates_alerts`; `test_idle_workers::test_ipo_worker_idle_stops_after_one_read` | PRESERVED |
| Watchlists CRUD with venue identity | `/api/watchlists` | `test_workstation_features::test_watchlist_venue_identity_and_persistence` | PRESERVED |
| Recorded holdings CRUD and CSV, separate from paper | `/api/holdings/recorded*` | `test_holdings::test_recorded_holdings_are_atomic_persistent_and_separate_from_paper`; `l5-guardian` (real) | PRESERVED |
| Broker snapshot views | `/api/holdings/broker/{dataset}/refresh` | `test_holdings::test_account_access_requires_static_ip_and_projects_only_allowed_fields` | PRESERVED |
| Investor analysis card per symbol | Research Terminal gate panel | `l6-research` (gate panel mount); `test_investor_routes::test_route_returns_latest_gate` | CHANGED (shared gate panel) |

## 6. AI Buddy
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Buddy chats, turns, stop | `buddy.py` (`/api/buddy/chats`, `/turns/{id}/events`) | `test_discovery_buddy::test_buddy_reuses_verified_data_records_history_and_cannot_order`; `::test_buddy_resolves_tata_power_and_values_stated_holding_without_ai`; `l6-research` (Buddy drawer round trip) | CHANGED (global drawer, Ctrl+/; classic tab kept) |
| Buddy cannot place orders | buddy | `test_discovery_buddy::test_buddy_reuses_verified_data_records_history_and_cannot_order` | PRESERVED |
| Price alerts (stale ignored, fire once) | `/api/buddy/alerts` | `test_discovery_buddy::test_price_alert_ignores_stale_quotes_and_notifies_once` (function level; no HTTP test) | PRESERVED |
| Buddy analysis on real data, redaction, race 409 | `buddy_analysis.py` (`/api/buddy-analysis`) | `test_buddy_analysis::test_analysis_assembles_real_data_and_marks_missing`; `::test_every_number_in_ai_text_is_redacted`; `::test_duplicate_turn_race_is_409` | NEW |
| Buddy uses the same news as the AI | `buddy_analysis.py` | `test_buddy_analysis::test_news_catalysts_risks_and_cloud_never_sees_headlines`; `news-buddy` | NEW |

## 7. Intelligence and news
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Event correlation, quarantine, market detectors | `intelligence.py` | `test_intelligence::test_event_correlation_duplicate_sources_and_conflicting_implications`; `::test_market_detectors_require_completed_bars_and_do_not_infer_identity` | PRESERVED |
| Intelligence settings and source health | `/api/intelligence/settings`, `/status` | `test_intelligence::test_intelligence_routes_persist_settings_review_and_apply_local_origin`; `terminal.e2e.mjs` ("Settings saved") | PRESERVED |
| External evidence projection (no raw private fields) | `external_evidence.py` | `test_workstation_activity::test_external_evidence_projection_never_contains_raw_private_fields` | PRESERVED |

## 8. Tracking
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Tracking registry (track, list, untrack, validation) | `tracking.py`, `/api/tracking`, Radar > Tracking | `test_tracking::test_track_list_untrack`; `::test_validation`; `l3-radar` ("track: reason required, persisted through the real API") | NEW |
| Local-origin only, GET writes nothing | tracking routes | `test_tracking::test_non_local_host_refused`; `::test_get_does_not_create_table_and_tolerates_missing` | NEW |
| News never overwrites the user's tracking reason | news worker | `test_news_worker::test_news_does_not_overwrite_user_tracking_reason` | NEW |

## 9. Forecasting and Lab
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Forecast engine (cone, scenarios, refuses short history) | `forecasting/engine.py`, `GET /api/forecast/{symbol}`, `ws/forecast.js` | `test_forecasting_engine::test_deterministic`; `::test_short_history_refused`; `::test_route_ok_refused_fixture_and_validation`; `l7-forecast` | NEW |
| Forecast walk-forward reliability | forecasting | `test_forecasting_engine::test_walk_forward_real_scores_and_insufficient` | NEW |
| Portfolio guardian positions view | `guardian_routes.py` (`/api/guardian/positions`), `ws/guardian.js` | `test_guardian_routes::test_guardian_positions_join_open_position`; `l5-guardian` | NEW |
| Performance Lab (performance, backtest, stress, sessions, reports) | `ws/lab.js` | `l9-lab` (honest empty state; synthetic fills; settings save bar) | CHANGED (relocated from Portfolio/Performance) |
| Demo dataset (test-only, purgeable) | `demo_routes.py`, seed | `test_demo_seed::test_every_new_row_is_marked_and_purge_removes_all`; `::test_purge_reverses_fees_and_cash_exactly`; `demo-dataset` | NEW |

## 10. Settings
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Preferences apply, persist, record previous values | `/api/preferences`, `/history` | `test_api::test_settings_apply_persist_and_record_previous_values`; `terminal.e2e.mjs` ("Saved and applied") | PRESERVED |
| Engine config | `/api/engine` (`engine_routes.py:59`) | `test_p0_fixes::test_task2_configurable_cpu_ram_bounded_tiers_and_pipelining` covers the settings at function level. No test calls `GET/PUT /api/engine`; navigation specs only load the view | UNTESTED |
| AI router and priority | `/api/ai-router`, `/readiness` | `test_router_readiness::test_readiness_checks_role_capability_and_local_model_inventory`; `test_ai_router_chart::test_cloud_outage_and_bad_output_fall_through_to_installed_ollama`; `terminal.e2e.mjs` | PRESERVED |
| AI router test, reset, Ollama discovery | `/api/ai-router/test`, `/reset`, `/ollama` | `test_ai_router_chart::test_gemini_save_discovery_and_credential_preservation` (discovery at function level). `/test` and `/reset` have no route test | UNTESTED |
| AI providers (save, credential, test, quota) | `/api/providers*` | `test_ai_router_chart::test_gemini_quota_switches_model_and_recovers_after_restart`; `::test_free_mode_excludes_paid_and_zero_pricing_does_not_verify_model`; `l6-research` (mocked provider) | PRESERVED |
| Private and restricted evidence never goes to cloud | router | `test_ai_router_chart::test_restricted_evidence_never_uses_cloud`; `::test_private_evidence_uses_loopback_backup_and_excludes_remote_compatible` | PRESERVED |
| Intelligence and news source settings | `ws/settings-x.js`, `/api/news/sources*` | `news-settings` spec; `test_news_routes::test_put_source_rejects_foreign_host` | CHANGED (consolidated in Settings) |
| Execution controls and brokerage | Settings > Trading & Risk | `l9-lab` (Settings: sticky save bar, ids intact); `terminal.e2e.mjs` | CHANGED |
| Security: host, origin and framing | middleware | `test_security_hardening::test_tricky_hosts_rejected`; `::test_anti_framing_headers_on_every_response`; `redesign-safety` (Host header 403) | PRESERVED |
| Vendored chart library | `GET /vendor/lightweight-charts.js` | `test_security_hardening` references lightweight-charts; `terminal.e2e.mjs` renders the chart | PRESERVED |

## 11. Notifications and activity
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Notification preferences, priority, secret redaction | `activity_routes.py` (`/api/workstation/notifications`) | `test_workstation_activity::test_notification_priority_preference_reconnect_and_secret_projection`; `terminal.e2e.mjs` ("Notification preferences saved") | PRESERVED |
| Activity events, mark read, reconnect | `/api/workstation/events`, `/read`, `/stream` | `test_workstation_activity::test_expired_duplicate_proposal_and_paper_events_match_ledger`; `terminal.e2e.mjs` | PRESERVED |
| Decision and fill detail drawers | `/api/workstation/decision/{id}`, `/fill/{id}` | `test_workstation_activity::test_expired_duplicate_proposal_and_paper_events_match_ledger` (ledger parity). No route test for the detail drawers | UNTESTED |
| Live activity feed | `GET /api/activity`, `activity.js` | `test_api::test_background_scan_runs_without_browser_and_holds`; `l2-mission` | PRESERVED |
| Additive migration keeps ledger | DB | `test_workstation_activity::test_additive_migration_preserves_ledger_and_verified_v1_restore`; `test_workstation_features::test_upgrade_and_verified_backup_preserve_existing_ledger` | PRESERVED |
| News activity view (what the AI did with news) | `GET /api/news/activity`, `ws/news-ui.js` | `test_news_worker::test_activity_events_have_waiting_for`; `news-mission-decisions` | NEW |

## 12. Upstox data (read-only)
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Connection, status, test, disconnect | `/api/upstox/*` | `test_upstox_engine::test_connection_routes_stream_disconnect_redaction_and_read_only_gate` | PRESERVED |
| Token stored via DPAPI, not plaintext | `upstox_secret.py` | `test_upstox_engine::test_dpapi_does_not_store_plaintext` | PRESERVED |
| V3 binary ticks and freshness | `upstox_wire.py` | `test_upstox_engine::test_v3_binary_tick_and_freshness`; `test_phase_two::test_tier_delta_and_full_proto_preserve_depth_and_ignore_bad_frames` | PRESERVED |
| Data explorer (`/api/upstox/data/{dataset}`) | `upstox_routes.py` | `test_upstox_engine` uses `/api/upstox/data/funds-margin` | PRESERVED |
| Retry-After honoured, budgets, 31st request blocked | upstox | `test_workstation_activity::test_upstox_retry_after_stops_repeated_rest_calls`; `test_phase_two::test_budget_group_one_wins_and_31st_request_remains_blocked` | PRESERVED |
| Account access needs a static IP | holdings | `test_holdings::test_account_access_requires_static_ip_and_projects_only_allowed_fields` | PRESERVED |
| Instruments catalogue | `GET /api/upstox/instruments` | `test_workstation_activity::test_catalog_handles_bse_groups_and_suspensions`; `test_phase_two::test_parallel_catalogue_fixture_fetches_8872_once_and_notifies_before_completion` | PRESERVED |
| No live Upstox in fixture or shortlist mode | `shortlist_app`, fixtures | `test_shortlist_app::test_fixture_mode_never_reaches_live_upstox` | NEW |

## 13. UI workspaces and routes
All 8 primary routes plus sub-views are in `redesign-routes.spec.mjs` ("route #... shows the right container", "no reload, state kept"). `redesign-quality.spec.mjs` runs a11y, overflow and 0 console errors per route.

| Workspace or route | Where it lives now | Evidence | Status |
|---|---|---|---|
| `#mission` (Mission Control, includes `#monitor`) | `ws/mission.js` | `l2-mission` (empty state, real decision briefing, pause/resume/stop) | NEW (replaces Overview) |
| `#radar` (Opportunity Radar: Ranked, Funnel, Tracking, Momentum, Volume, Breakouts, Sectors, Events, Governance, IPOs, Long-term, Watchlists) | `ws/radar.js` | `l3-radar` (sort, filter, row click, sub-views) | NEW (replaces Scanner) |
| `#decisions` (All, Timeline, Holds) | `ws/decisions.js` | `l4-decisions` (filters, detail, timeline, holds) | NEW |
| `#guardian` (Paper, Real, Rotation, Risk) | `ws/guardian.js` | `l5-guardian` (paper, real, rotation refusal verbatim, risk) | NEW (replaces Portfolio and Holdings) |
| `#research-terminal` (Overview, Financials, Technicals, Ownership, Corporate, Peers, Scenarios, Runs) | `ws/research-terminal.js` | `l6-research` | NEW (replaces Research Studio) |
| `#terminal` (Trading Terminal) | `ws/terminal-x.js` | `l8-terminal` (selection sync, sticky Emergency Stop, manual BUY refusal text) | CHANGED |
| `#lab` (Performance Lab) | `ws/lab.js` | `l9-lab` | NEW (replaces Performance and Backtest) |
| `#settings` (10 groups) | `ws/settings-x.js` | `l9-lab` (Settings); `news-settings` | CHANGED |
| Legacy hashes `#overview #command #chart #scanner #session #ai-center #live #monitor #agents #ai-router #usage #research-studio #market-research #buddy #investment #intelligence #portfolio #performance #holdings #research #upstox #providers #engine #intelligence-settings #risk #notifications #system #recovery` and empty hash | `terminal.js` router, "Classic views" group in `index.html` | `redesign-routes` ("legacy hash #... resolves"); `workspace-navigation.e2e.mjs` (all 30 hashes, none show "Workspace unavailable"); `l1-shell` (legacy and unknown hashes) | PRESERVED |
| Shell: Ctrl+K palette, skip link, rail collapse, mobile drawer | `ws/shell.js`, `index.html` | `l1-shell` | CHANGED |
| Back/forward, keyboard tabs, history | `terminal.js` | `redesign-routes` ("back and forward move between workspaces"); `workspace-navigation.e2e.mjs` | PRESERVED |
| Viewport and overflow at 3 sizes | all | `redesign-quality`; `workspace-viewport.e2e.mjs`; `redesign-perf` | PRESERVED |
| Chart, indicators, replay, fullscreen, CSV | `terminal.js`, `chart-indicators.js` | `terminal.e2e.mjs` (chart workflow); `workstation-bugs.e2e.mjs` | PRESERVED |
| Demo banner (503 handling) | `ws/demo-banner.js` | `banner-503`; `test_demo_seed::test_demo_banner_flag_follows_env` | NEW |
| Base `index.html` element ids | `index.html` | structural diff: 600 of 600 base ids still present | PRESERVED |

## 14. New features
### 14a. News intelligence
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Source registry (default off and unverified; foreign hosts and HTTP rejected) | `news_sources.py`, `PUT /api/news/sources/{key}` | `test_news_sources::test_defaults_disabled_unverified`; `::test_set_feed_rejects_foreign_host_and_http`; `test_news_routes::test_put_source_rejects_foreign_host` | NEW |
| Verify a source (never invent one) | `POST /api/news/sources/{key}/verify` | `test_news_sources::test_verify_source_records_failure_reasons`; `test_news_routes::test_verify_uses_injected_fetch_in_tests` | NEW |
| Safe fetch: allowlist, ETag/304, 429 backoff, no XML entities | `news_sources.py` | `test_news_sources::test_parse_rejects_entity`; `::test_304_returns_empty_and_keeps_etag`; `::test_429_sets_backoff_and_raises` | NEW |
| Classify by source class, injection is only text | `news_classify.py` | `test_news_classify::test_official_never_downgraded_by_rumour_word`; `::test_sanitize_strips_markup_and_injection_is_just_text` | NEW |
| Match story to listing (name, ISIN, BSE code, 5000 listings under 1s) | `news_match.py` | `test_news_match::test_same_isin_prefers_nse`; `::test_index_handles_5000_listings_under_1s` | NEW |
| Story store, syndication dedup, official filing counts alone | `news_store.py` | `test_news_store::test_three_syndicated_copies_one_story_zero_official_origins`; `::test_official_filing_counts_alone_for_research_evidence` | NEW |
| Risk tiers; no clearing by silence; no manual clear | `news_risk.py` | `test_news_risk::test_serious_unverified_not_cleared_by_silence`; `::test_no_manual_clear_function_exists`; `::test_resolve_critical_requires_matching_official_newer_evidence` | NEW |
| Worker cycle: fetch, track, queue research, caps | `news_worker.py` | `test_news_worker::test_cycle_chain_tracks_and_queues_research_for_shortlisted_only`; `::test_cycle_caps_ai_research_per_cycle_10`; `::test_worker_idle_when_all_disabled_no_db_write` | NEW |
| Negative story on an open position queues re-evaluation, not an order | `news_worker.py` | `test_news_worker::test_negative_story_on_open_position_queues_reeval_not_order` | NEW |
| News in AI evidence: no raw headlines to cloud, unverified cannot approve | `engine.py`, `news_*` | `test_news_engine::test_cloud_projection_has_no_raw_headlines`; `::test_injection_headline_does_not_change_outcome`; `::test_news_influence_recorded_on_decision` | NEW |
| News API (sources, stories, risks, activity) | `news_routes.py` (`/api/news/*`) | `test_news_routes::test_routes_shapes` | NEW |
| News UI in Mission, Radar, Guardian, Research, Decisions, Buddy, Settings | `ws/news-ui.js` and each workspace | `news-mission-decisions`; `news-radar-guardian-research`; `news-buddy`; `news-settings`; `news-policies` | NEW |

### 14b. Proactive shortlisting
| Feature | Where it lives now | Evidence | Status |
|---|---|---|---|
| Config: sizes (pool >= detail >= ai), windows, quotas | `shortlist_config.py` | `test_shortlist_config::test_defaults_match_spec`; `::test_size_order_validated`; `::test_window_ist_boundaries_and_fallback` | NEW |
| Stage 1 data: 5000 keys in 10 quote calls, backfill, bhavcopy | `shortlist_data.py` | `test_shortlist_data::test_5000_keys_10_quote_calls`; `::test_bhavcopy_supersedes_provisional_and_recomputes` | NEW |
| Features (SQL equals Python reference, no zero-fill) | `shortlist_features.py` | `test_shortlist_features::test_sql_matches_python_reference`; `::test_missing_benchmark_gives_rs_none_not_zero` | NEW |
| Per-horizon ranking, quotas, hysteresis | `shortlist_rank.py` | `test_shortlist_rank::test_horizons_isolated`; `::test_hysteresis_no_flap`; `::test_one_listing_per_isin` | NEW |
| Stage 3 detail screen | `shortlist_detail.py` | `test_shortlist_detail::test_issuer_wide_gate_hold`; `::test_fingerprint_changes_only_on_material_change` | NEW |
| Stage 4 research: caps, dedup, resume | `shortlist_research.py` | `test_shortlist_research::test_outstanding_cap_2`; `::test_dedup_same_fingerprint`; `::test_resume_respects_estop_and_caps` | NEW |
| Main Brain: consolidation, no execution path | `shortlist_brain.py` | `test_shortlist_brain::test_no_execution_path`; `::test_consolidate_table`; `test_shortlist_engine_hint::test_hint_only_reorders` | NEW |
| Event triggers (price, official event, fundamentals, better opportunity) | `shortlist_triggers.py`, `shortlist_news` | `test_shortlist_triggers::test_replay_is_idempotent`; `test_shortlist_news::test_material_story_creates_single_trigger` | NEW |
| Scheduler: priority, aging, AIMD, 429 pause | `shortlist_scheduler.py` | `test_shortlist_scheduler::test_priority_order`; `::test_aimd_increase_and_halve`; `::test_session_share_and_429_pause` | NEW |
| Pipeline: streaming, resume after crash, wake rate limit | `shortlist_pipeline.py` | `test_shortlist_pipeline::test_streaming_stage3_before_stage1_finishes`; `::test_resume_from_cursor_after_crash`; `::test_wake_rate_limited` | NEW |
| Startup recovery and missed-event gaps | `shortlist_recovery.py` | `test_shortlist_recovery::test_recover_records_gap_and_requeues`; `::test_recover_under_200ms_on_5000_rows` | NEW |
| Store: progressive publish, snapshots | `shortlist_store.py` | `test_shortlist_store::test_publish_revision_and_since`; `::test_failed_publish_rolls_back_revision` | NEW |
| Routes (`/api/shortlist`, telemetry, gaps, wake, candidates, settings) | `shortlist_routes.py` | `test_shortlist_routes::test_shapes`; `::test_wake_requires_local_origin`; `::test_get_writes_nothing` | NEW |
| App wiring: mounted, recovery once, worker only under flag | `app.py` | `test_shortlist_app::test_router_mounted`; `::test_recover_called_once_at_startup`; `::test_fixture_flag_starts_worker` | NEW |
| Mission Control shortlist panel and closed-app state | `ws/shortlist-panel.js` | `shortlist-panel`; `l2-mission` (shortlist region) | NEW |
| End-to-end workflow and benchmark | `scripts`, `docs/benchmarks` | `shortlist-workflow`; `shortlist-benchmark`; `test_benchmark_shortlist::test_small_run_shape`; `::test_refuses_network` | NEW |
