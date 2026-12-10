# Agent and engine configuration

1. Connect the Upstox market feed and configure eligible models in **AI integrations → AI Router**.
2. Set the scan interval, shortlist size, minimum score, timeout, cooldown, daily candidate cap and clarification limit in **Autonomous engine**.
3. Open **Trading session** and select **Validate & start**. Use monitor-only mode to test scanning. Choose **Autonomous paper** to explicitly authorize simulated entries. Use **Agent review** and **AI usage** to inspect backend activity after starting a session.
4. The manual emergency stop can veto new entries. The backend continues operating with the browser closed. Pausing entries or the scanner leaves the managed-position protection worker running.

The market scanner ranks fresh prices across the configured universe without using AI. For shortlisted symbols the backend collects recent Upstox candles, instrument news and an income statement, then runs five role-specific reviews concurrently. Evidence is treated as untrusted input. Approval requires five validated approvals with recognized evidence and zero blocking objections. On disagreement it optionally requests one clarification, records it, and retains the initial veto. Missing or expired inputs, a timeout, an invalid response, or exhausted provider budget causes a hold.

Order parameters come from deterministic code. Verified Momentum uses a fresh normal-session cash equity quote and confirmed eligible trading series. The ledger sizes a whole-share buy under authorized capital, available cash, stop distance, open stop-risk exposure, recent volume and the ₹2,500 per-trade ceiling. The per-position stop-risk budget defaults to ₹50. The 2% stop and 4% target are simulator rules. Persisted protection can trigger an exit without new AI analysis when a fresh eligible quote is available. Stops remain pending when the feed is stale, disconnected or closed.

Manual paper buys and sales require their corresponding opt-in on the active paper session. The session’s instrument scope and cutoff apply. Protected managed paper positions follow their existing exit policy. Actual broker and manually recorded holdings have no simulated inventory effect.

## Research readiness

In **AI integrations → AI Router**, check the model profile registry and readiness reasons. A saved provider key alone does not register a model. Automatic routing tries the next eligible route when a preferred provider is unavailable or rejects the request. Free Only respects the confirmed provider plan, model capability, request allowance and cooldown. For local-only evidence, register an installed model with Ollama or a supported OpenAI-compatible HTTP endpoint on loopback.

In **Autonomous engine**, enable external processing for projected market metrics to allow authorized cloud providers to receive the reduced evidence packet. To extend that permission to News and Critical Review for **independent research and AI Buddy**, also enable **Cloud fallback for projected News and Critical Review in independent research**. News receives publication metadata and can return HOLD or REJECT. Restricted paper entry reviews still require local inference. Diagnostic prompts and evidence-bearing reviews are separate checks.

Use **Use free cloud backup for independent research if local models fail** to keep independent research local-first while enabling a narrower fallback. The cloud backup receives selected market metrics, reported valuation ratios and publication metadata. The setting applies to AI Buddy and independent Market Research and leaves paper-entry permissions under their existing controls. On this workstation, the compatible provider is LM Studio on loopback with the `nexus-local-qwen` profile.

**Market research** and **Live AI Activity** distinguish requests dispatched, parsed provider responses, validated votes, complete analyses, partial analyses and failures. A completed deterministic screen with AI disabled can return a ranked watchlist. A focused job with zero valid model reviews records a failed AI analysis and retains the verified market evidence. Historical research cannot authorize execution.

Token budgets reserve conservatively before sending requests. Provider-reported usage replaces reservations on successful responses with valid usage fields. Failed or unknown-usage attempts retain reservations. Dollar cost estimates use the model profile’s rates. The execution route is paper-only.

Outstanding items include editable prompts, per-role tool permissions and budgets, additional risk checkpoints, richer evidence freshness, and external notifications.

## AI Router · 0.6

1. Open **AI integrations** and choose a provider. Paste its API key in **New API key**, enable inference, and save. You can save a credential before choosing a model. For Gemini, the official API base URL can be left blank. Enable **Confirmed free project tier** after checking the account’s billing tier. [Gemini API compatibility](https://ai.google.dev/gemini-api/docs/openai) · [Gemini pricing](https://ai.google.dev/gemini-api/docs/pricing)
2. Use **Discover model IDs** in **AI Router** to list models available through the configured provider. Register the model ID, context limit and local request cap. Enable **Complex analysis** for models suitable for research and critical review. Cloud free models require an independently checked tier on the model profile and on the provider account. OpenRouter uses a specific `:free` model ID. [OpenRouter models](https://openrouter.ai/docs/api/api-reference/models/get-models) · [Groq rate limits](https://console.groq.com/docs/rate-limits)
3. Use **Test** on a registered free or local model to validate a small structured response. **Test backup route** omits the primary route for that probe and calls the next eligible model. Paid inference requires a paid profile with both rates, an explicitly authorized routing policy and positive session, daily and monthly spend limits. The default is **Free only**.
4. Set optional per-agent preferences and provider order. Automatic routing can use a different eligible model on failure. In manual mode, analysts need a specific registered model preference. Failed, missing or malformed reviews leave the proposal ineligible for entry.
5. For local inference, start Ollama and check the installed and loaded models in the router. Nexus shows available system memory, disk, logical CPUs, Windows GPU adapters and reported model VRAM use. An installed model with room in available RAM is a candidate for an inference test. [Ollama Windows](https://docs.ollama.com/windows) · [Installed models](https://docs.ollama.com/api/tags) · [Loaded models](https://docs.ollama.com/api/ps)

The router displays local request limits and measured latency from recorded attempts. Provider dashboards remain authoritative for billing and remote quota balances. A Gemini provider-level quota can affect all models in the same project. Model-specific throttling can leave other models eligible. [Gemini quota scopes](https://ai.google.dev/gemini-api/docs/rate-limits)
