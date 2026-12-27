# RIAAN Wealth — Task 1/10 Completion Report

> **Task:** Repository Research & Complete Technical Architecture
> **Date Completed:** 2026-12-27 (UTC)
> **Status:** **Complete — Awaiting User Approval (Do NOT start Task 2 automatically)**
> **Application Code Written:** **None** (documentation/architecture only, strictly per Task 1 rules)

---

## 1. Deliverables Generated

All 10 required architecture documents have been saved in `docs/architecture/`:

1. [VIBE_TRADING_RESEARCH.md](./VIBE_TRADING_RESEARCH.md) — Deep inspection of 20 subsystems from actual source code
2. [REPOSITORY_FEATURE_MATRIX.md](./REPOSITORY_FEATURE_MATRIX.md) — 52-row feature comparison & classification matrix
3. [RIAAN_SYSTEM_ARCHITECTURE.md](./RIAAN_SYSTEM_ARCHITECTURE.md) — Modular monolith blueprint, Mermaid diagram, portfolio accounting & backtesting engines
4. [RIAAN_AGENT_ARCHITECTURE.md](./RIAAN_AGENT_ARCHITECTURE.md) — 12-agent roster, DAG orchestration, schemas, Reviewer gates
5. [RIAAN_DATA_SOURCE_MATRIX.md](./RIAAN_DATA_SOURCE_MATRIX.md) — Zero-cost (₹0/mo) feasibility across Indian, global, crypto & macro sources
6. [RIAAN_DATABASE_BLUEPRINT.md](./RIAAN_DATABASE_BLUEPRINT.md) — Full PostgreSQL 16 schema blueprint & Mermaid ER diagram
7. [RIAAN_SECURITY_ARCHITECTURE.md](./RIAAN_SECURITY_ARCHITECTURE.md) — 5-layer read-only boundary, Indian PII masking, hardening, audit hash-chain
8. [RIAAN_DEVELOPMENT_ROADMAP.md](./RIAAN_DEVELOPMENT_ROADMAP.md) — Exact 10-task sequential roadmap with dependencies & acceptance criteria
9. [LOCAL_HARDWARE_AND_MODEL_REPORT.md](./LOCAL_HARDWARE_AND_MODEL_REPORT.md) — Live hardware audit & local Ollama model evaluation
10. [TASK_1_COMPLETION_REPORT.md](./TASK_1_COMPLETION_REPORT.md) — This executive summary

---

## 2. Executive Summary

### Repository Inspection Summary
- **Reference:** `HKUDS/Vibe-Trading` (`vibe-trading-ai` `0.1.21`)
- **Upstream Commit SHA:** `e3cc15a0ad9f6f67dceba9d36f0fafbbd9f293e8` (`2026-12-26 20:54:41 +0800`, PR #2695)
- **Scale Inspected:** 1,343 Python source files (`agent/src/`), 1,256 test files (`agent/tests/`), 86 `SKILL.md` skills, 29 desk role YAML cards, 19 backtest engines, 50 data loaders, React 19/Vite frontend.
- **License:** MIT (with Apache 2.0 Qlib definitions & non-copyrightable math formulas noted in `NOTICE`). RIAAN will be **independently implemented** rather than copied.
- **Critical Gap Found in Vibe-Trading:** Zero grep matches for `groww`, `amfi`, `mfapi`, `camsonline`, `kfintech`, or `casparser`; SQLite/DuckDB/flat-file persistence only (no PostgreSQL/SQLAlchemy/Alembic/Redis); Chinese-language MF skills; live/paper trading execution code present.

### Most Valuable Vibe-Trading Concepts to Reuse (Conceptually)
- `LoopPorts` kernel separation, stall watchdog, and forced text-only synthesis.
- `[E<n>]` evidence-ID citation binding & bounded specialist handoffs.
- `ToolRegistry` registration-time read-only firewall (`host_tool_name()` pattern).
- Data-gateway circuit breaker, staleness tags, and strict provenance tracking.
- `IndiaEquityEngine` delivery rules & cost stack (T+1, STT, stamp duty, GST, exchange/SEBI fees, DP charge).
- `memory/store.py` ownership protection + pre-write PII/secret blocker (extended for Indian PAN/Aadhaar/BOID).
- `governance/ledger.py` hash-chained append-only audit log (adapted to PostgreSQL `audit_logs`).
- `pytest-socket` offline unit test enforcement, local `@fontsource` fonts, hardened Docker Compose.

### Vibe-Trading Concepts Explicitly Excluded
- Live/paper order execution, mandate runtime, and broker order APIs (`src/live/`, `src/paper/`, `equity_orders.py`).
- Shell/code-editing LLM tools (`bash_tool`, `edit_file_tool`, `write_file_tool`).
- IM channel bots (Telegram/Slack/Discord/Feishu/DingTalk/QQ/WeCom).
- China/HK/TW/KR/BR/AR/VN market loaders & LangChain dependency bloat.
- Writable `.env` mounts in Docker and cloud-scale 600K–1M token agent budgets.

### Local Hardware Assessment & Recommended Local AI Model
- **Audited Environment (`devbox` VM):** Ubuntu 24.04.5 LTS, Intel Xeon Platinum 8581C (4 cores / 4 threads), **15 GiB RAM** (+ 8 GiB swap), **no GPU (CPU-only)**, **85 GB free disk**, Python 3.12.16, Node v22.23.5, Docker 29.10.0. PostgreSQL, Redis, and Ollama are **not** preinstalled on the host (Postgres & Redis will run in Docker Compose).
- **Primary Recommended Model:** **`qwen2.5:7b` (Q4_K_M, ~4.7 GB)** *(benchmark against `qwen3:8b` in Task 5)* with `num_ctx=8192`, `OLLAMA_NUM_PARALLEL=1`.
- **Fallback / Fast Model:** **`qwen2.5:3b` (Q4_K_M, ~1.9 GB)** for low-RAM hosts, routing, or quick summaries.
- **Caveat:** If you intend to run RIAAN on a personal laptop/desktop/GPU rig instead of this VM, re-run the Section 6 audit command in `LOCAL_HARDWARE_AND_MODEL_REPORT.md` to confirm whether a 14B model is feasible.

### Final Technology Stack & System Architecture
- **Modular Monolith:** FastAPI + SQLAlchemy 2.x + Alembic + Pydantic v2 + PostgreSQL 16 (optional `pgvector`) + Redis 7 + Apache Parquet + APScheduler/worker + encrypted local vault.
- **AI (`RIAAN Core`):** Thin custom Ollama REST `LLMClient` + DAG orchestrator (`concurrency=1` for LLM) + 12 YAML-configured specialist agents + read-only `ToolRegistry` + on-demand Indian-adapted `SKILL.md` registry + PII-guarded `research_memory`.
- **UI:** React 19 + TypeScript + Vite + Tailwind + Zustand + ECharts (`@fontsource` local fonts) + React Native (Expo) mobile app over private VPN (Tailscale/WireGuard).
- **Accounting & Backtesting:** Strict `Decimal` append-only ledger + FIFO tax lots + single canonical `xirr` + broker/CAS reconciliation; isolated Parquet backtester with India T+1/cost stack, walk-forward/OOS, Monte Carlo, VaR/CVaR, HRP.

### Data Integration Feasibility (₹0 / Month Budget)
- **Indian Mutual Funds (Discovery + NAV):** **100% feasible at ₹0** via manual **CAMS/KFintech CAS PDF** parsed locally with open-source MIT `casparser` + daily official **AMFI `NAVAll.txt`** + **`api.mfapi.in`** historical backfill.
- **Indian Equities & ETFs:** Groww CSV/contract note imports + NSDL/CDSL CAS + optional Groww Free-Trial portfolio API (verify duration & static-IP rules) + NSE/BSE EOD Bhavcopy + `yfinance` fallback.
- **Global Equities, ETFs & Crypto:** `yfinance` (unofficial personal research) + **CCXT public** endpoints (zero exchange API keys) + FRED/RBI macro data.
- **Excluded (Cost/Regulatory):** Groww Paid API (₹499/mo + GST), Sahamati Account Aggregator (regulated FIUs only, high compliance cost), commercial `casparser.in` SaaS (privacy leak + paid).

### Security & Read-Only Boundary
- **5-Layer Enforcement:** API (no mutating routes, OpenAPI contract test) → Service (`ReadOnlyBrokerAdapter` + DB `CHECK (access_mode='read_only')`) → Tool Registry (`host_tool_name()` firewall) → Agent (least-privilege allowlists + post-validator) → Broker (read-only facade + zero private crypto keys).
- **Privacy:** OS keyring / encrypted vault, Indian PII blocker (PAN, Aadhaar, BOID, Folio), password-in-memory CAS parsing, hash-chained PostgreSQL `audit_logs`, hardened Docker containers.

### Ten-Task Roadmap Overview
1. Research & Architecture *(Completed)*
2. Backend & Database Foundation
3. Portfolio Accounting Engine
4. Financial Data Integrations
5. RIAAN Core AI Engine
6. Specialist Financial Agents (12)
7. Quantitative Research & Backtesting
8. Web Application
9. Mobile Application & Automation
10. Security, Testing & Production Readiness

---

## 3. Open Risks & Unresolved Decisions (Confirm Before / During Relevant Tasks)

1. **Target Deployment Host:** Will RIAAN run primarily on a personal laptop/desktop/Mac (Apple Silicon) or a Linux home server/cloud VM? *(Affects Ollama model sizing & Docker Compose config in Task 2 / Task 5.)*
2. **Groww Free Trial Eligibility & SEBI Static-IP Rule:** Confirm whether you prefer **Groww CSV/CAS manual import only** (zero token hassle, 100% permanent ₹0) or also want the **optional Groww Free-Trial read-only adapter** (requires daily 2FA & check against SEBI's 1 Apr 2026 static-IP framework).
3. **MFCentral API Status:** Commercial vendor `casparser.in` reported MFCentral's third-party API shutdown in Sept 2025, while AMFI filings confirm the investor portal remains active in 2026. Plan currently uses direct CAMS/KFintech CAS mailback PDFs — no dependency on MFCentral API.
4. **Live `NSE` Bhavcopy & `CCXT` Reachability:** Smoke-test exact live UDiFF Bhavcopy URLs and India-reachable public crypto exchange endpoints during Task 4.
5. **Mutual Fund & Tax Scope:** Confirm Indian tax year rules (STCG/LTCG equity vs debt MF vs VDA 30%) as versioned configuration tables during Task 3/7.
6. **Git Commit Preference:** Confirm whether you would like these 10 Task 1 architecture documents committed & pushed to `origin/main` in `RIAAN-Financial-Intelligence`.

---

## 4. Next Step

**Waiting for your review and approval before starting Task 2 (Backend & Database Foundation).**
