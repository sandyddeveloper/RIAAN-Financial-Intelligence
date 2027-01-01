# RIAAN Wealth — 10-Task Development Roadmap

> **Total Roadmap:** Exactly **10 sequential tasks** (Task 1 complete; Tasks 2–10 pending approval).
> **Rule:** No task starts automatically. Each task must pass its tests and acceptance criteria before proceeding.

---

## Dependency Graph

```mermaid
flowchart LR
    T1["Task 1<br/>Research &<br/>Architecture"] --> T2["Task 2<br/>Backend & DB<br/>Foundation"]
    T2 --> T3["Task 3<br/>Portfolio<br/>Accounting"]
    T2 --> T4["Task 4<br/>Financial Data<br/>Integrations"]
    T3 --> T4
    T3 --> T5["Task 5<br/>RIAAN Core<br/>AI Engine"]
    T4 --> T5
    T5 --> T6["Task 6<br/>Specialist<br/>Agents (12)"]
    T3 --> T7["Task 7<br/>Quant Research<br/>& Backtesting"]
    T4 --> T7
    T6 --> T7
    T3 --> T8["Task 8<br/>Web App<br/>(React + TS)"]
    T6 --> T8
    T7 --> T8
    T8 --> T9["Task 9<br/>Mobile App &<br/>Automation"]
    T9 --> T10["Task 10<br/>Security, Testing<br/>& Prod Readiness"]
```

---

## Task 1: Research and Architecture *(Current — Completed in Documentation)*
- **Objective:** Inspect `HKUDS/Vibe-Trading`, audit hardware/environment, verify zero-cost financial data feasibility, and deliver the complete technical blueprint.
- **Features:** Reference audit (20 areas), feature matrix, system/agent/data/DB/security architecture, hardware & local LLM plan, 10-task roadmap.
- **Modules Involved:** Documentation only (`docs/architecture/`).
- **Dependencies:** None.
- **Deliverables:** All 10 required Markdown architecture documents.
- **Testing Requirements:** Verify citations, upstream commit SHA, hardware measurements, and cross-document consistency.
- **Acceptance Criteria:** Zero architectural guesswork remaining; zero application code written.
- **Estimated Complexity:** Medium.
- **Risks:** Data-provider term changes (Groww, NSE, MFAPI); cloud VM vs user physical machine hardware delta.
- **Completion Condition:** User reviews and explicitly approves Task 1 blueprint to unlock Task 2.

---

## Task 2: Backend and Database Foundation
- **Objective:** Stand up the clean FastAPI modular monolith, PostgreSQL 16 + Alembic migrations, Redis 7, Docker Compose, authentication, audit hash-chain, and CI/test harness.
- **Features:** Config/secret management, Argon2id owner auth + JWT/refresh cookies, CORS/Host DNS-rebinding guard, append-only hash-chained `audit_logs`, health/readiness endpoints, initial Alembic schema covering core entities, `pytest-socket` offline test setup.
- **Modules Involved:** `backend/app/{main,config,core,db,api/v1/auth,api/v1/health,api/v1/settings}`, `docker-compose.yml`, `docker/`.
- **Dependencies:** Task 1 approved.
- **Deliverables:** Running Docker Compose stack (`postgres`, `redis`, `backend`), initial Alembic migration, OpenAPI contract test asserting zero forbidden order endpoints, passing unit/integration tests.
- **Testing Requirements:** Unit tests (auth, hashing, audit chain tamper detection, CORS/Host rejection); Postgres integration tests (migrations up/down, DB `CHECK` constraint `access_mode = 'read_only'`, append-only triggers).
- **Acceptance Criteria:** `docker compose up` succeeds cleanly; `/api/v1/health` reports DB & Redis OK; audit chain tamper test fails closed.
- **Estimated Complexity:** Medium.
- **Risks:** Docker networking/permissions on host OS; Alembic `NUMERIC` precision mismatches.
- **Completion Condition:** CI green + clean DB seed + owner login verified.

---

## Task 3: Portfolio Accounting Engine
- **Objective:** Build the deterministic, `Decimal`-only portfolio accounting engine supporting all asset classes, corporate actions, taxes, FX, returns, snapshots, and reconciliation.
- **Features:** Append-only `transactions` ledger + reversals; FIFO `tax_lots` tracking (Indian STCG/LTCG holding-period classification); corporate actions (splits, bonuses, dividends, IDCW reinvest); multi-currency FX conversion (`fx_rates`); cost basis, realised/unrealised P&L, XIRR (single canonical solver with explicit errors), CAGR, TWR, MWR; daily `portfolio_snapshots`; broker/CAS reconciliation engine.
- **Modules Involved:** `backend/app/accounting/`, `backend/app/api/v1/portfolio.py`.
- **Dependencies:** Task 2.
- **Deliverables:** Pure-Python accounting core, DB repository layer, REST endpoints for manual transactions/holdings/snapshots/reconciliation, golden-master test fixtures.
- **Testing Requirements:** Exact `Decimal` verification against hand-calculated Excel/spreadsheet ground truth covering SIPs, partial redemptions, bonus 1:1, split 5:1, IDCW reinvest, USD stock with FX swing, fees/STT/GST, zero-crossing XIRR edge cases, and reconciliation drift detection.
- **Acceptance Criteria:** Zero `float` usage inside monetary/unit accounting paths; 100% pass on golden-master accounting suite.
- **Estimated Complexity:** High.
- **Risks:** Edge cases in mutual fund switch-in/switch-out, fractional crypto units, Indian LTCG grandfathering/rate changes.
- **Completion Condition:** All accounting endpoints live & tested against realistic multi-asset sample portfolio.

---

## Task 4: Financial Data Integrations (Zero-Cost First)
- **Objective:** Implement the unified read-only data gateway, circuit breaker, Parquet store, and India-first zero-cost providers — including local CAS PDF mutual fund discovery and Groww CSV/optional-trial ingestion.
- **Features:** Provider protocol + fallback chain + Redis rate limits + circuit breaker + staleness tags; **AMFI `NAVAll.txt`** daily sync; **`api.mfapi.in`** historical NAV backfill; **local CAMS/KFintech CAS PDF parser** (`casparser` open-source, review-before-commit workflow); **Groww CSV/Excel holdings & contract note importer** (+ optional read-only Groww Free-Trial adapter if active); **NSDL/CDSL CAS parser**; **NSE/BSE EOD Bhavcopy** ingestor; **`yfinance`** global/fallback adapter; **CCXT public** crypto adapter (zero API keys); **FRED / RBI** macro & FX loader.
- **Modules Involved:** `backend/app/data_gateway/`, `backend/app/providers/`, `backend/app/api/v1/{market,imports}.py`, Parquet writer.
- **Dependencies:** Tasks 2 & 3.
- **Deliverables:** Working providers with live smoke tests (clearly gated as `integration`), Parquet catalog (`historical_prices`), CAS upload/preview/commit/reconcile pipeline, provider health dashboard endpoint.
- **Testing Requirements:** Offline mocked tests (`pytest-socket`) for every parser & circuit-breaker transition; anonymized sample PDF/CSV fixtures; idempotency test (re-uploading same CAS creates zero duplicate transactions).
- **Acceptance Criteria:** User can upload real CAMS/KFintech CAS + Groww CSV locally, discover unknown MF folios, reconcile against ledger, and sync daily NAV + NSE/global/crypto prices at ₹0/mo.
- **Estimated Complexity:** High.
- **Risks:** NSE URL/format changes, MFAPI downtime, CAMS/KFintech PDF layout variations, Groww Free-Trial static-IP limits, exchange geo-blocks.
- **Completion Condition:** End-to-end import + EOD sync verified with graceful fallback & staleness warnings.

---

## Task 5: RIAAN Core AI Engine
- **Objective:** Build the lightweight, provider-agnostic AI engine (`RIAAN Core`) with **local Ollama as the zero-egress default** plus optional **BYOK cloud/custom providers** (Google Gemini, Anthropic Claude, OpenAI-compatible endpoints), strict read-only tool firewall, on-demand skill registry, evidence ledger, and PII-guarded research memory.
- **Features:** Unified `LLMClient` protocol & adapters (`OllamaAdapter`, `GeminiAdapter`, `AnthropicAdapter`, `OpenAICompatibleAdapter`) with JSON-schema structured output, timeout/retry, and model capability check; `SecretCipher`-encrypted BYOK key management (never returned in API responses); deterministic **Cloud Egress PII Scrubbing Gate** (explicit opt-in required before sending sanitized prompts to cloud LLMs); kernel loop with stall watchdog + forced text-only synthesis; serialized local LLM queue (`concurrency = 1` for Ollama); `ToolRegistry` with 5-layer read-only firewall + deterministic call cache; `SkillRegistry` (on-demand Markdown/YAML loader with starter Indian-market skills); PostgreSQL-backed `EvidenceLedger` (`[E<n>]` provenance + `llm_provider`/`llm_model` metadata); `research_memory` with Indian PII blocker (PAN, Aadhaar, BOID, Folio, card, key) & user-ownership protection.
- **Modules Involved:** `backend/app/ai_core/` (`llm/`, `tools/`, `skills/`, `memory/`), `backend/app/api/v1/research.py`.
- **Dependencies:** Tasks 2, 3, & 4.
- **Deliverables:** Working `/api/v1/research/query` (REST + SSE progress streaming), encrypted BYOK provider configuration endpoints, 6+ core India-adapted finance skills (`SKILL.md`), tool firewall, cloud-egress PII scrubbing, & BYOK key-redaction test suites.
- **Testing Requirements:** Unit tests with fake `LLMClient` verifying adapter normalization, loop termination, stall watchdog, forbidden tool rejection, PAN/Aadhaar memory rejection, cloud-egress PII scrubbing, BYOK key encryption/redaction, evidence ID binding, and prompt-injection `<untrusted-data>` wrapping. Integration smoke test against local Ollama model (and optional mocked/gated cloud adapter tests).
- **Acceptance Criteria:** Zero forbidden tools can register; PII and raw BYOK keys never leak into `research_memory`, logs, or cloud prompts; single-agent query cites `[E<n>]` accurately across local or configured BYOK providers.
- **Estimated Complexity:** High.
- **Risks:** Small local quantized models emitting malformed tool calls/JSON; slow CPU inference latency; accidental PII egress to cloud LLMs if scrubbing gate is bypassed.
- **Completion Condition:** Reliable structured responses from local Ollama and configured BYOK adapters within target latency and privacy guarantees.

---

## Task 6: Specialist Financial Agents (12 Agents)
- **Objective:** Implement the 12 specialist agents, DAG orchestrator, deterministic-first execution routing, Chief Investment synthesis, and mandatory Independent Reviewer audit.
- **Features:** YAML role definitions & Pydantic output schemas for all 12 agents (Chief Investment Intelligence, Indian Stock, Global Equity, Mutual Fund, ETF, Crypto, Technical, Fundamental, Quant Research, Portfolio Risk Manager, Macro Research, Independent Reviewer); `TopologicalSorter` DAG executor; configurable active/per-agent `llm_provider` + `llm_model` routing; deterministic-only default for Technical/ETF/Quant/Risk calculations; Independent Reviewer hybrid gate (freshness, citation verification, numeric tolerance check, bias/blind-spot critique); `recommendations` persistence with user accept/dismiss/defer workflow and model provenance.
- **Modules Involved:** `backend/app/agents/`, `backend/app/ai_core/orchestrator.py`, `backend/app/api/v1/recommendations.py`.
- **Dependencies:** Task 5.
- **Deliverables:** Complete 12-agent roster, report generator (`research_reports` + SHA-256 verification bundle + `nh3` HTML sanitization), SSE streaming of DAG execution steps.
- **Testing Requirements:** Deterministic golden tests for intent routing, citation verification stripping uncited numbers, stale-data flagging, Reviewer downgrade power, and partial-failure graceful degradation. Local Ollama end-to-end eval on 5 benchmark prompts (Indian stock, MF overlap/review, portfolio risk, macro view, crypto risk).
- **Acceptance Criteria:** Recommendations always include Reviewer verdict, evidence references, and data warnings; zero hallucinated portfolio figures.
- **Estimated Complexity:** High.
- **Risks:** Run duration on CPU-only hardware if too many LLM agents activate; mitigated by selective routing (4–6 agents max) & deterministic-first defaults.
- **Completion Condition:** All 5 benchmark evaluation scenarios complete reliably with verified provenance.

---

## Task 7: Quantitative Research and Backtesting
- **Objective:** Build the independent quantitative analytics, portfolio optimization, and backtesting engine completely isolated from live broker connections.
- **Features:** Vectorized Parquet backtester; India cash-equity rule engine (T+1 delivery, no overnight short, configurable circuit bands, versioned STT/exchange/SEBI/stamp-duty/GST/DP cost stack); Mutual Fund SIP / step-up / exit-load / expense-ratio simulator; slippage & benchmark comparison (Nifty 50 TRI proxy, S&P 500, BTC); walk-forward validation & explicit IS/OOS splits; Monte Carlo GBM/bootstrap simulations; VaR, CVaR (`cvar >= var`), GPD tail fit, Ulcer Index, drawdown analysis, Sharpe/Sortino/bootstrap Sharpe CIs; Hierarchical Risk Parity (HRP) & tax-aware cash-inflow rebalancing; look-ahead & survivorship bias safeguards/warnings.
- **Modules Involved:** `backend/app/quant/`, `backend/app/api/v1/backtest.py`, read-only tools wired into Quant/Risk agents.
- **Dependencies:** Tasks 3, 4, & 6.
- **Deliverables:** Backtest runner (worker-process isolated with CPU/memory caps), Parquet equity/trade artifacts, `risk_metrics` & `backtest_runs` persistence, bias-check report module.
- **Testing Requirements:** Mathematical invariant tests (`cvar >= var`, zero-cost vs cost-drag ordering, look-ahead guard test using shifted future prices, T+1 same-day sell block, HRP weights sum to 1.0, Indian delivery cost-stack arithmetic).
- **Acceptance Criteria:** Independent Reviewer automatically audits every backtest run and blocks "robust" claims when OOS split or transaction costs are missing.
- **Estimated Complexity:** High.
- **Risks:** Survivorship bias on free public equity universes (must display explicit warning rather than hiding it); memory spikes during large Monte Carlo runs.
- **Completion Condition:** Equity, MF SIP, and multi-asset backtests run reproducibly with SHA-256 artifact hashes.

---

## Task 8: Web Application (React + TypeScript + Vite)
- **Objective:** Build the privacy-first, responsive web interface covering portfolio monitoring, CAS discovery, AI research console, backtesting lab, reports, and settings.
- **Features:** Owner login; Dashboard (net worth, P&L, XIRR, allocation, drift, staleness badges, alerts); Portfolio & Holdings (multi-asset, tax lots, reconciliation diff view); Mutual Funds & CAS Import Wizard (upload PDF → password in memory only → preview parsed folios/txns → confirm commit); Market Research & 12-Agent Console (live SSE DAG progress, inline clickable `[E<n>]` citations, Reviewer verdicts); Backtesting & Risk Lab (ECharts equity curve, drawdown, correlation heatmap, Monte Carlo fan chart, HRP allocation); Reports Archive; Settings (Ollama model selector, provider health, backup status, read-only badge). Local `@fontsource` fonts only.
- **Modules Involved:** `frontend/src/{pages,components,stores,api,types}/`.
- **Dependencies:** Tasks 3, 6, & 7.
- **Deliverables:** Production Vite build served cleanly via Docker, Vitest + React Testing Library suite, OpenAPI-generated TypeScript API types.
- **Testing Requirements:** Component tests, CAS wizard flow tests, SSE reconnection tests, XSS sanitization checks on rendered Markdown.
- **Acceptance Criteria:** Zero external CDN/font/analytics requests in browser Network tab; all pages usable on desktop & mobile web viewports.
- **Estimated Complexity:** High.
- **Risks:** Complex chart/table performance on large transaction histories; mitigated by server-side pagination & ECharts canvas rendering.
- **Completion Condition:** Full end-to-end user journey (login → CAS upload → sync NAV → run AI review → view report & backtest) works smoothly in browser.

---

## Task 9: Mobile Application and Automation
- **Objective:** Deliver the React Native (Expo) companion mobile app and production background scheduler/notification automation.
- **Features:** React Native app (dashboard summary, holdings, mutual fund SIP tracker, alerts inbox, recommendation review & accept/dismiss, quick AI research Q&A, biometric app lock); secure private connectivity guidance (Tailscale/WireGuard VPN); APScheduler/worker cron jobs (daily AMFI NAV sync ~23:30 IST, NSE Bhavcopy ~19:00 IST, FX update, nightly portfolio snapshot, weekly portfolio drift & risk brief, nightly stale-data & reconciliation check, automated encrypted backups).
- **Modules Involved:** `mobile/`, `backend/app/scheduler/`, `backend/app/notifications/`.
- **Dependencies:** Task 8.
- **Deliverables:** Buildable Expo mobile project reusing `/api/v1`, background worker container with healthcheck, notification rule engine.
- **Testing Requirements:** Scheduler idempotency & retry tests, missed-job catch-up tests, notification dedup tests, mobile screen/hook tests.
- **Acceptance Criteria:** Phone accesses local RIAAN securely over VPN; scheduled daily jobs execute reliably without manual intervention.
- **Estimated Complexity:** Medium–High.
- **Risks:** Mobile background push privacy (keep sensitive ₹ figures out of third-party APNs/FCM payloads — send generic "New alert in RIAAN" pings or rely on in-app/local polling).
- **Completion Condition:** Automated EOD sync + snapshot + alert cycle verified over multiple consecutive runs.

---

## Task 10: Security, Testing and Production Readiness
- **Objective:** Harden, audit, benchmark, and verify backup/restore so RIAAN Wealth is ready for continuous personal daily use.
- **Features:** Full security audit (OpenAPI forbidden-action check, 5-layer read-only penetration tests, prompt-injection red-teaming, PII-leak scan across logs/DB/prompts, `pip-audit`/`npm audit`, Docker hardening verification); end-to-end Playwright smoke suite; load/latency benchmarking on actual host hardware; automated nightly encrypted backup (`pg_dump` + Parquet + encrypted vault via `age`/GPG) **plus tested full restore drill**; operations runbook (`INSTALL.md`, `BACKUP_RESTORE.md`, `PRIVACY_AUDIT.md`, `UPGRADING.md`).
- **Modules Involved:** Whole stack, `tests/e2e/`, `docker/backup/`, `docs/ops/`.
- **Dependencies:** Task 9.
- **Deliverables:** Security & test audit report, passing CI/E2E suite, verified backup+restore transcript, production release tag `v1.0.0`.
- **Testing Requirements:** Zero critical/high dependency CVEs; clean restore to blank Postgres + volume produces identical portfolio valuation & valid `audit_logs` hash chain; 7-day soak test with zero memory leaks or stuck scheduler jobs.
- **Acceptance Criteria:** All strict read-only, privacy, accounting accuracy, and reliability gates passed.
- **Estimated Complexity:** Medium.
- **Risks:** Uncovered host-specific Ollama OOMs or backup restore gaps caught here (that's the point of Task 10).
- **Completion Condition:** User sign-off on v1.0.0 production readiness.
