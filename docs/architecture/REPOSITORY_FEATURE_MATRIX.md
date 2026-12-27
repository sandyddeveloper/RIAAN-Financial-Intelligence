# Repository Feature Matrix: Vibe-Trading vs RIAAN Wealth

> **Reference:** `HKUDS/Vibe-Trading` at commit `e3cc15a0ad9f6f67dceba9d36f0fafbbd9f293e8` (inspected `2026-12-27 UTC`)
> **License:** MIT (independent implementation chosen for RIAAN Wealth; no blind copying)
> **Classification Legend:**
> - **Reuse concept** — Study and replicate the architectural pattern independently in RIAAN.
> - **Independently implement** — Build from scratch tailored to RIAAN's stack (PostgreSQL, Ollama, FastAPI, Decimal ledger).
> - **Adapt for Indian markets** — Adapt domain rules/methodology specifically for SEBI/AMFI/NSE/BSE/Indian tax/CAS.
> - **Optional future feature** — Useful later (post-MVP), not required in initial 10-task build.
> - **Not required** — Explicitly excluded (violates recommendation-only rule, privacy-first goal, or non-target market).

| # | Feature / Subsystem | Vibe-Trading Path (Verified) | RIAAN Classification | Notes & Rationale |
|---|---|---|---|---|
| 1 | Modular monolith + thin FastAPI assembler | `agent/api_server.py`, `agent/src/api/` | **Reuse concept** | Keep routers thin; domain logic in service modules. |
| 2 | Kernel / host loop separation (`LoopPorts`) | `agent/src/kernel/`, `agent/src/agent/loop_driver.py` | **Reuse concept** | Clean testable turn scheduler with watchdogs & cancellation. |
| 3 | Stall watchdog & forced text-only finalization | `agent/src/agent/loop_watchdog.py` | **Reuse concept** | Prevents local LLM infinite tool-call loops. |
| 4 | Untrusted observation wrapping (`<background-results>`) | `agent/src/agent/loop_driver.py` | **Reuse concept** | Mitigates indirect prompt injection from web/news/doc feeds. |
| 5 | Multi-agent Desk DAG (`TopologicalSorter`) | `agent/src/desk/lead.py`, `playbook.py` | **Reuse concept** | Use DAG ordering, but serialize LLM calls (concurrency=1) for local Ollama. |
| 6 | Declarative YAML role cards | `agent/src/desk/roles/*.yaml` (29 roles) | **Reuse concept** | Distill to 12 focused RIAAN roles with strict Pydantic output schemas. |
| 7 | Evidence ID citation binding (`[E<n>]`) | `agent/src/desk/evidence_capture.py`, `lead.py` | **Reuse concept** | Prevents hallucinated numbers; enforce deterministic data provenance. |
| 8 | Independent Reviewer role | `agent/src/desk/roles/independent_review.yaml` | **Reuse concept** | Mandate challenge of stale data, overfitting, and unsupported claims. |
| 9 | Bull/Bear debate role | `agent/src/desk/roles/bull_bear_debate.yaml` | **Optional future feature** | Heavy token cost on local 7B–8B models; invoke only on user request. |
| 10 | LLM abstraction (`langchain-core` / `openai`) | `agent/src/providers/llm.py` | **Independently implement** | Replace LangChain with lightweight `LLMClient` adapter targeting Ollama first. |
| 11 | Ollama provider configuration | `agent/src/providers/llm_providers.json` (L532–540) | **Reuse concept** | Override infeasible `qwen2.5:32b` default with hardware-appropriate model. |
| 12 | On-demand Skill Registry (`SKILL.md` + YAML) | `agent/src/skills/` (86 skills) | **Reuse concept** | Progressive disclosure keeps local LLM prompts small. |
| 13 | Mutual Fund Analysis skill (China A-share) | `agent/src/skills/fund-analysis/SKILL.md` | **Adapt for Indian markets** | Author English skills for SEBI/AMFI categories, Direct vs Regular, TER, exit load, rolling alpha, SIP/XIRR. |
| 14 | ToolRegistry + `host_tool_name()` firewall | `agent/src/agent/tools.py` | **Reuse concept** | Strict read-only enforcement at registration and dispatch time. |
| 15 | Deterministic readonly tool replay cache | `agent/src/agent/tools.py` (`deterministic=True`) | **Reuse concept** | Avoids redundant fetches & recomputation inside a turn. |
| 16 | Shell / File-edit tools (`bash_tool`, `edit_file_tool`, `write_file_tool`) | `agent/src/tools/` | **Not required** | High RCE/security risk; RIAAN agents use typed read-only tools only. |
| 17 | Unified market-data gateway + circuit breaker | `agent/src/data_gateway/` | **Reuse concept** | Per-provider cooldown, half-open probes, provenance, staleness flags. |
| 18 | Redis-backed cache & job queue | Not in Vibe-Trading (per-process RAM/disk) | **Independently implement** | RIAAN uses Redis for shared cache, rate-limit buckets, and scheduler/job coordination. |
| 19 | AMFI daily NAV / MFAPI historical NAV | **Absent** (0 grep hits) | **Adapt for Indian markets** | Critical for Indian MF valuation and benchmarking. |
| 20 | CAMS / KFintech / MFCentral CAS PDF import | **Absent** (0 grep hits) | **Adapt for Indian markets** | Essential to discover unknown mutual fund holdings locally. |
| 21 | Groww read-only broker connector | **Absent** (0 grep hits) | **Adapt for Indian markets** | User's actual broker is Groww (free trial / CSV / contract note support). |
| 22 | Zerodha / Dhan / Shoonya / mStock / OpenAlgo connectors | `agent/src/trading/connectors/` | **Optional future feature** | Keep read-only connector interface broker-agnostic for future brokers. |
| 23 | NSE/BSE Bhavcopy EOD ingestor | **Absent** | **Adapt for Indian markets** | Reliable official ₹0 EOD Indian equity/ETF pricing & delivery volume. |
| 24 | yfinance / Yahoo loader | `agent/backtest/loaders/yfinance_loader.py` | **Independently implement** | Wrap as unofficial fallback for US/global equities, ETFs, and India fallback. |
| 25 | CCXT public crypto loader | `agent/backtest/loaders/ccxt_loader.py` | **Independently implement** | Public read-only endpoints only — zero API keys/private endpoints. |
| 26 | China/HK/TW/KR/BR/AR/VN loaders (`akshare`, `tushare`, `baostock`, etc.) | `agent/backtest/loaders/` | **Not required** | Out of scope; adds massive fragile dependency weight. |
| 27 | FRED / RBI macro data integration | `agent/src/tools/fred_macro_tool.py` | **Adapt for Indian markets** | Add RBI repo rate, India CPI, 10Y G-Sec, USD/INR reference rate alongside FRED US rates. |
| 28 | Deterministic `Decimal` portfolio ledger | Partial (`journal_returns.py` uses `Decimal`, mixed with `float`) | **Independently implement** | Strictly `NUMERIC` / `Decimal` end-to-end in PostgreSQL with immutable double-entry-style event log. |
| 29 | Single authoritative `xirr` / CAGR / TWR / MWR | Duplicate `xirr` in `fundmath.py` & `performance.py` | **Independently implement** | One canonical implementation with explicit error types (`NoSignChangeError`, `NonConvergenceError`). |
| 30 | Broker/CAS vs Ledger reconciliation | Not dedicated in Vibe-Trading | **Independently implement** | Detect folio drift, missing dividends, splits, bonuses, unit rounding discrepancies. |
| 31 | Corporate actions (splits, bonuses, dividends, mergers) | `agent/backtest/action_history.py` | **Adapt for Indian markets** | Handle Indian bonus ratios, face-value splits, IDCW reinvestment/payout. |
| 32 | India equity backtest engine (T+1, STT, GST, stamp duty, circuits) | `agent/backtest/engines/india_equity.py` | **Adapt for Indian markets** | Re-implement with config-driven versioned Indian tax/fee schedules + STCG/LTCG modeling. |
| 33 | Mutual fund SIP & exit-load backtester | **Absent** | **Adapt for Indian markets** | Model step-up SIPs, exit loads, expense ratio drag, Direct vs Regular comparison. |
| 34 | Walk-forward, OOS, Monte Carlo, VaR/CVaR, GPD tail | `agent/src/quantlib/risk.py`, `crossvalidation.py` | **Independently implement** | Enforce strict point-in-time slicing, survivorship-bias warnings, and `cvar >= var` invariants. |
| 35 | Portfolio optimization (HRP, inverse-variance) | `agent/src/quantlib/portfolio.py` | **Independently implement** | Extend with Indian tax-aware / cash-inflow-first rebalancing suggestions. |
| 36 | Alpha Zoo (Qlib158, Alpha101, GTJA191) | `agent/src/factors/zoo/` | **Optional future feature** | Keep architecture extensible; not required for MVP wealth management. |
| 37 | Research memory + PII/credential write guard | `agent/src/memory/store.py` | **Adapt for Indian markets** | Move to PostgreSQL (`research_memory`); add PAN, Aadhaar, BOID, Folio masking. |
| 38 | Report verification SHA-256 bundle | `agent/src/reports/verification.py` | **Reuse concept** | Tamper-evident hash digests for backtest/research reports without leaking holdings. |
| 39 | Hash-chained append-only audit log | `agent/src/governance/ledger.py` | **Reuse concept** | Store hash-chained audit events in PostgreSQL `audit_logs` table (avoid O(n) file rescan). |
| 40 | Read-only capability matrix | `agent/src/trading/capability_matrix.py`, `profiles.py` | **Reuse concept** | Enforce `READ_ONLY` at 5 layers; zero write capabilities defined anywhere. |
| 41 | Live / Paper order execution & mandate engine | `agent/src/live/`, `agent/src/paper/`, `equity_orders.py` | **Not required** | Strictly prohibited — RIAAN is recommendation-only. |
| 42 | Options Lab / derivatives payoff & Greeks UI | `agent/src/api/options_routes.py`, `OptionsLab.tsx` | **Optional future feature** | Beyond initial equity/MF/ETF/crypto wealth scope. |
| 43 | IM channels (Telegram/Slack/Discord/Feishu/DingTalk/QQ/WeCom) | `agent/src/channels/` | **Not required** | Keep MVP strictly local web + React Native mobile push/local notifications. |
| 44 | Voice transcription (`faster-whisper`) | `pyproject.toml` `[voice]` extra | **Optional future feature** | Nice-to-have later; heavy for CPU-only hardware. |
| 45 | React 19 + TS + Vite + Tailwind + Zustand + ECharts | `frontend/package.json` | **Reuse concept** | Local `@fontsource` fonts (zero external font CDN leakage). |
| 46 | Electron desktop wrapper | `desktop/electron/` | **Optional future feature** | Web app via Docker + React Native mobile covers desktop/phone cleanly. |
| 47 | Hardened Docker Compose (`cap_drop: ALL`, `read_only: true`) | `docker-compose.yml` | **Reuse concept** | Remove writable `.env` bind mount; use encrypted config store. |
| 48 | `pytest-socket` offline test discipline + Vitest | `pyproject.toml`, `frontend/package.json` | **Reuse concept** | Prevent accidental network flakiness in unit tests. |
| 49 | PostgreSQL + SQLAlchemy + Alembic schema | **Absent** (SQLite + DuckDB + flat files) | **Independently implement** | ACID transactions, strict `NUMERIC` types, clean relational schema, migrations. |
| 50 | React Native mobile app | **Absent** | **Independently implement** | Scheduled for Task 9; consumes same FastAPI `/api/v1` endpoints over local/VPN network. |
| 51 | Copy-trading / multi-tenant SaaS / billing | **Absent / N/A** | **Not required** | Personal, locally hosted single-owner (multi-profile ready) platform. |
| 52 | Local-first DuckDB/Parquet historical store | `pyproject.toml` (`duckdb>=1.2.0`) | **Independently implement** | Parquet files partitioned by market/symbol for fast vectorized backtests; PostgreSQL for metadata/ledger. |

---

## Summary Counts

| Classification | Count |
|---|---|
| Reuse concept | 18 |
| Independently implement | 14 |
| Adapt for Indian markets | 9 |
| Optional future feature | 5 |
| Not required | 6 |
| **Total** | **52** |
