# RIAAN Wealth — System Architecture Blueprint

> **Application:** RIAAN Wealth | **AI Engine:** RIAAN Core | **Research Engine:** RIAAN Research
> **Tagline:** *Your Wealth. Your Intelligence. Your Decisions.*
> **Architecture Style:** Modular Monolith (single FastAPI backend + background worker + PostgreSQL + Redis + Ollama)
> **Autonomy Boundary:** Strictly **Recommendation-Only** (zero trade/order/transfer execution paths)

---

## 1. Architectural Principles

1. **Modular Monolith Over Microservices:** A single-owner, locally hosted platform gains nothing from distributed-system complexity (Kafka, Kubernetes, gRPC meshes). Clean Python package boundaries inside one backend repository allow strict separation of concerns, ACID database transactions, zero network serialization overhead, and easy Docker Compose operation.
2. **Deterministic Math, Probabilistic Language:** PostgreSQL + Python `Decimal` computes all portfolio accounting, holdings, XIRR, taxes, and risk numbers. Local LLMs (`RIAAN Core`) **never** invent or overwrite authoritative financial values; they interpret tool outputs and cite exact provenance IDs.
3. **Privacy-First Local Hosting:** All portfolio records, CAS PDFs, credentials, prompts, research memory, and LLM inference stay on the user's machine. Zero recurring AI API fees and zero paid market-data APIs in the initial ₹0 budget design.
4. **India-First, Multi-Asset Ready:** First-class modeling for INR base currency, NSE/BSE equities & ETFs, AMFI mutual fund schemes, CAMS/KFintech CAS discovery, Indian FY (Apr–Mar), STCG/LTCG concepts, USD/INR FX conversion, US/global equities, and crypto spot holdings.
5. **Defense-in-Depth Read-Only:** Enforced structurally across API, service, tool registry, agent, and broker integration layers — never via system prompt alone.

---

## 2. Technology Stack

| Layer | Technology | Rationale |
|---|---|---|
| **Backend API** | Python 3.12, FastAPI, Pydantic v2, Uvicorn | Async I/O, strict typed schemas, automatic OpenAPI spec for web/mobile clients. |
| **ORM & Migrations** | SQLAlchemy 2.x (async), Alembic | Explicit relational modeling, strict `NUMERIC` decimal mapping, reproducible schema migrations. |
| **Relational DB** | PostgreSQL 18 (optional `pgvector` extension) | ACID transactions for accounting ledger, rich indexing, JSONB for structured agent payloads & evidence. |
| **Time-Series / Backtest Store** | Apache Parquet (read via Polars/Pandas/DuckDB) | Compact columnar local storage for multi-year OHLCV and NAV series; keeps PostgreSQL lean. |
| **Cache & Queue** | Redis 7 | Shared quote/NAV caching, provider rate-limit token buckets, SSE pub/sub, background job locking. |
| **Background Scheduler** | APScheduler (or ARQ / Celery-lite on Redis) in dedicated worker process | Runs EOD NAV/Bhavcopy sync, daily FX update, portfolio snapshots, scheduled research briefs. |
| **AI Engine (`RIAAN Core`)** | Ollama (local REST API) + thin custom `LLMClient` | Zero recurring cost, hardware-tuned quantized models, no mandatory LangChain bloat. |
| **Document Storage** | Encrypted local volume (`/data/vault/`) | Stores uploaded CAS PDFs, contract notes, exported reports with file-level checksums. |
| **Web Frontend** | React 19, TypeScript, Vite, Tailwind CSS, Zustand, ECharts, `@fontsource` | Fast local SPA, interactive financial charts, zero external font/CDN calls. |
| **Mobile Frontend** | React Native (Expo) | Reuses `/api/v1` REST + SSE endpoints via local LAN / WireGuard / Tailscale VPN. |
| **Deployment** | Docker Compose (hardened containers) | Single-command reproducible local deployment with automated backups. |

---

## 3. High-Level Architecture Diagram

```mermaid
flowchart TB
    subgraph Clients["User Interfaces (Local / VPN Only)"]
        WEB["Web App (React + TS + Vite)"]
        MOB["Mobile App (React Native)"]
    end

    subgraph Edge["API & Security Layer (FastAPI Modular Monolith)"]
        AUTH["Auth & Session Guard<br/>(Argon2, JWT/Cookie, Host/CORS Guard)"]
        API["REST + SSE Routers (/api/v1/*)<br/>Read-Only Policy Enforced"]
    end

    subgraph CoreServices["Domain Services"]
        ACCT["Portfolio Accounting Engine<br/>(Decimal Ledger, Cost Basis, XIRR, Recon)"]
        INGEST["Data Ingestion & Gateway<br/>(Circuit Breaker, Staleness, Normalizer)"]
        QUANT["Quant & Backtest Engine<br/>(Risk, HRP, Walk-Forward, India Costs)"]
        REPORT["Report & Export Service<br/>(Markdown, HTML/nh3, SHA-256 Digest)"]
        NOTIF["Notification Service<br/>(Alerts, Stale Data, Drift, Local Push)"]
    end

    subgraph AI["RIAAN Core & RIAAN Research"]
        ORCH["Orchestrator (DAG Scheduler)<br/>LLM Concurrency = 1"]
        AGENTS["12 Specialist Agents<br/>(YAML Role Cards + Pydantic Schemas)"]
        REVIEW["Independent Reviewer<br/>(Evidence & Bias Audit)"]
        TOOLS["Read-Only Tool Registry<br/>(Capability Firewall + Cache)"]
        SKILLS["Finance Skill Registry<br/>(On-Demand Markdown/YAML Skills)"]
        MEM["Persistent Research Memory<br/>(PII-Guarded Facts & Theses)"]
        LLM["LLMClient Adapter<br/>(Ollama REST API)"]
    end

    subgraph Background["Background Worker"]
        SCHED["Scheduler (EOD Sync, Snapshots,<br/>Health Checks, Briefs)"]
    end

    subgraph Storage["Local Persistence Layer"]
        PG[("PostgreSQL 18<br/>Ledger, Metadata, Agents,<br/>Audit Chain, Optional pgvector")]
        REDIS[("Redis 7<br/>Cache, Rate Limits,<br/>Job Locks, Pub/Sub")]
        PARQ[("Parquet Store<br/>Historical OHLCV & NAV")]
        DOCS[("Encrypted Local Vault<br/>CAS PDFs, Reports, Backups")]
    end

    subgraph External["Zero-Cost / Public External Sources (Read-Only)"]
        AMFI["AMFI NAVAll.txt / MFAPI"]
        NSE["NSE/BSE Bhavcopy & Disclosures"]
        GROWW["Groww Free-Tier / CSV Import"]
        CAS["CAMS / KFintech CAS PDFs<br/>(Manual Upload -> Local Parser)"]
        YF["yfinance (Global / Fallback)"]
        CCXT["CCXT Public Crypto APIs"]
        MACRO["RBI DBIE / FRED Macro"]
    end

    OLLAMA["Local Ollama Server<br/>(localhost:11434)"]

    WEB --> AUTH
    MOB --> AUTH
    AUTH --> API
    API --> ACCT
    API --> INGEST
    API --> QUANT
    API --> REPORT
    API --> ORCH
    API --> NOTIF

    SCHED --> INGEST
    SCHED --> ACCT
    SCHED --> NOTIF
    SCHED --> ORCH

    ORCH --> AGENTS
    AGENTS --> REVIEW
    AGENTS --> TOOLS
    AGENTS --> SKILLS
    AGENTS --> MEM
    ORCH --> LLM
    AGENTS --> LLM
    LLM --> OLLAMA

    TOOLS --> ACCT
    TOOLS --> INGEST
    TOOLS --> QUANT
    TOOLS --> MEM

    ACCT --> PG
    ACCT --> PARQ
    INGEST --> PG
    INGEST --> PARQ
    INGEST --> REDIS
    INGEST --> DOCS
    QUANT --> PARQ
    QUANT --> PG
    MEM --> PG
    REPORT --> DOCS
    REPORT --> PG
    NOTIF --> REDIS
    NOTIF --> PG

    INGEST --> AMFI
    INGEST --> NSE
    INGEST --> GROWW
    CAS --> INGEST
    INGEST --> YF
    INGEST --> CCXT
    INGEST --> MACRO
```

---

## 4. Module Layout (Recommended Target Structure for Tasks 2–10)

```text
riaan-wealth/
├── backend/
│   ├── app/
│   │   ├── main.py                  # Thin FastAPI app assembler
│   │   ├── config/                  # Pydantic Settings, encrypted secret loader
│   │   ├── api/v1/                  # REST + SSE routers (auth, portfolio, market, research, backtest, reports, settings)
│   │   ├── core/                    # Security, RBAC/read-only guard, audit hash-chain, logging redactor
│   │   ├── db/                      # SQLAlchemy models, session factory, Alembic migrations
│   │   ├── accounting/              # Decimal ledger, lot matching (FIFO), corporate actions, XIRR/TWR/MWR, reconciliation
│   │   ├── data_gateway/            # Provider protocol, circuit breaker, normalizer, staleness tracker, Parquet writer
│   │   ├── providers/               # amfi, mfapi, cas_parser, nse_bhavcopy, groww_readonly, yfinance, ccxt_public, macro
│   │   ├── quant/                   # Risk (VaR/CVaR/GPD/DD), HRP, India cost stack, backtest engine, Monte Carlo
│   │   ├── ai_core/                 # LLMClient (Ollama), DAG orchestrator, ToolRegistry, SkillRegistry, Memory, EvidenceLedger
│   │   ├── agents/                  # 12 YAML role definitions + deterministic pre/post validators
│   │   ├── reports/                 # Jinja2 + nh3 HTML sanitizer + SHA-256 verification bundle
│   │   ├── notifications/           # Rule evaluator (drift, staleness, concentration, drawdown) + dispatcher
│   │   └── scheduler/               # Worker entrypoint & cron/interval jobs
│   └── tests/                       # unit (offline via pytest-socket), integration, golden accounting fixtures
├── frontend/                        # React 19 + TS + Vite + Tailwind + Zustand + ECharts
├── mobile/                          # React Native (Expo) client
├── docker/                          # Dockerfiles, backup scripts, init SQL
├── docs/architecture/               # Task 1 blueprint documentation (this directory)
└── docker-compose.yml               # Hardened local composition
```

---

## 5. Component Responsibilities & Communication Patterns

| Component | Primary Responsibility | Sync / Async Boundary |
|---|---|---|
| **Auth & Session Guard** | Local owner login (Argon2id), short-lived JWT + HTTP-only refresh cookie, CSRF protection, Host/CORS allowlist, single-use SSE tickets. | Sync FastAPI dependency. |
| **API Layer (`/api/v1`)** | Schema validation, pagination, request correlation IDs, audit logging, SSE streaming of agent/backtest progress. | Async HTTP + SSE. |
| **Portfolio Accounting** | Single source of truth for transactions, lots, cost basis, corporate actions, FX conversion, realised/unrealised P&L, XIRR, CAGR, TWR, MWR, snapshots, reconciliation. | Async DB transactions (`SERIALIZABLE` or advisory lock on ledger writes). |
| **Data Ingestion & Gateway** | Fetches market/NAV/FX/macro data via ordered fallback chains, enforces per-provider Redis rate limits & circuit breakers, tags provenance + `fetched_at` + staleness. | Async `httpx` + threadpool for sync libs (`yfinance`, PDF parsing). |
| **RIAAN Core (`ai_core`)** | Manages Ollama calls (bounded concurrency=1), context budgeting, skill injection, read-only `ToolRegistry`, evidence citation checks, PII-guarded memory. | Background task queue + Redis pub/sub → SSE to UI. |
| **Quant & Backtest Engine** | Vectorized historical simulations on Parquet data, India T+1/STT/GST/stamp-duty/exit-load modeling, walk-forward/OOS, Monte Carlo, HRP. | CPU worker process pool (capped memory/time) so API stays responsive. |
| **Background Scheduler** | Daily AMFI NAV fetch (~23:30 IST), NSE Bhavcopy EOD fetch (~19:00 IST), FX update, daily portfolio snapshot, scheduled research briefs, stale-data alerts, nightly backups. | Separate Docker container running worker process against shared Postgres & Redis. |
| **Notification System** | Evaluates deterministic alert rules (e.g., equity weight drift > 5%, NAV stale > 3 business days, reconciliation mismatch, drawdown > threshold). Stores in Postgres; pushes to Web/Mobile via SSE / local notifications. | Event-driven + scheduled evaluation. |

---

## 6. Deployment & Backup Architecture

- **Docker Compose services:** `postgres` (volume-backed, loopback-only), `redis` (no persistence or AOF, loopback-only), `backend` (FastAPI on `127.0.0.1:8000`), `worker` (scheduler + heavy jobs), `frontend` (served via Nginx/Caddy on `127.0.0.1:5173` or unified reverse proxy).
- **Ollama:** Runs natively on host machine (to leverage host Metal/CUDA/ROCm/AVX-512 acceleration) and reached via `http://host.docker.internal:11434`, with explicit option to run an `ollama` Compose profile on CPU-only Linux hosts.
- **Backup & Recovery:** Automated nightly `pg_dump --format=custom` + Parquet snapshot + encrypted `/data/vault/` tarball compressed with `zstd` and encrypted with `age` / GPG to user-configured backup path; quarterly restore drill documented in Task 10.
- **Mobile Connectivity:** Never expose RIAAN directly to the public internet without TLS/VPN. Recommended pattern: **Tailscale / WireGuard private mesh VPN** between smartphone and home host.

---

## 7. Key Architectural Trade-Offs

| Decision | Chosen Option | Alternative Rejected | Why |
|---|---|---|---|
| Architecture style | Modular monolith | Microservices | Lower operational overhead for single-user local host; ACID ledger joins without Saga complexity. |
| Primary DB | PostgreSQL 18 | SQLite | Proper `NUMERIC` precision, concurrent API+worker writes, JSONB indexing, optional `pgvector`. |
| Historical prices | Parquet files | Storing millions of OHLCV rows in Postgres | 5–10x smaller on disk, fast vectorized backtests, simple backup separation. |
| AI orchestration | Custom thin DAG + `LLMClient` | LangGraph / CrewAI / LangChain | Predictable memory/prompt overhead on small local quantized models; zero hidden prompts. |
| LLM concurrency | Max 1 active Ollama call | Parallel agent calls | Prevents thrashing/KV-cache eviction on CPU or 6–12 GB VRAM consumer GPUs. |
| Financial math | Python `Decimal` (accounting) + `float64` (stats/MC) | All-float | Zero rounding drift on money/units while keeping numpy/scipy fast for Monte Carlo/HRP. |

---

## 8. Portfolio Accounting Engine Design (Deterministic Core)

> **Golden Rule:** LLMs **never** calculate authoritative portfolio values, unit balances, cost bases, taxes, or returns. All accounting uses Python `decimal.Decimal` (context precision `28`, rounding `ROUND_HALF_EVEN` for display/settlement where applicable) and PostgreSQL `NUMERIC(28, 10)`.

### 8.1 Supported Event Types
- **Equity / ETF / Crypto:** `buy`, `sell`, `transfer_in`, `transfer_out`, `fee`, `tax`.
- **Mutual Funds:** `sip` (mapped to lot-creating purchase with `origin='sip'`), `buy` (lumpsum), `redemption`, `switch_out` + linked `switch_in`, `idcw_payout`, `idcw_reinvest` (creates new lot at reinvestment NAV).
- **Cash:** `deposit`, `withdrawal`, `dividend`, `interest`, `fx_conversion`.
- **Corporate Actions:** `split` (ratio `ratio_num / ratio_den`, adjusts open lot quantities & unit costs proportionally so total cost basis is invariant), `bonus` (creates zero-cost bonus lot with new acquisition date for Indian tax lot integrity), `merger` / `demerger` (cost-basis split ratio stored explicitly), `name_change` / ticker migration.

### 8.2 Storage Separation: Raw vs Ledger vs Adjustments vs Snapshots
1. **Raw Records (`cas_imports`, `/data/vault/`):** Immutable original uploaded PDFs/CSVs with `file_sha256` + raw parsed JSON preview before commit.
2. **Canonical Transaction Ledger (`transactions`):** Append-only, deduplicated via `dedup_hash = SHA256(user_id || source_type || trade_date || instrument_id || folio_or_acct || txn_type || qty || unit_price || net_amount)`. Every correction creates a `reversal` entry (`is_reversal = true`, `reverses_txn_id`) plus a corrected entry — zero silent overwrites.
3. **Tax Lots (`tax_lots`):** FIFO-matched open/closed lots tracking `original_qty`, `remaining_qty`, `acquired_date`, `unit_cost_native`, and `unit_cost_base` (INR). Enables exact holding-period classification for Indian STCG/LTCG without distorting cost basis during bonus/split events.
4. **Adjustments:** Explicit `source_type = 'adjustment'` transactions requiring mandatory `notes` and `audit_logs` entry (e.g., reconciliation rounding adjustment for `±0.001` MF unit truncation).
5. **Materialized Holdings & Daily Snapshots (`holdings`, `portfolio_snapshots`):** Fully deterministic projections rebuildable from scratch from `transactions` + `corporate_actions` + `market_prices` + `fx_rates`.

### 8.3 Valuation, FX & Return Formulas
- **Currency Conversion:** Every foreign transaction stores **both** native amount and `fx_rate_to_base` on trade date (contract-note FX overrides market `fx_rates`). Unrealised P&L in INR separates **asset return** from **FX translation effect**.
- **Cost Basis & P&L:**
  - *Realised P&L (FIFO):* $\sum (\text{Proceeds}_{\text{net of fees/STT}} - \text{Lot Cost}_{\text{matched}})$
  - *Unrealised P&L:* $(\text{Qty}_{\text{remaining}} \times \text{Latest Price} \times \text{FX}_{\text{latest}}) - \text{Cost Basis}_{\text{remaining}}$
- **Returns (Single Canonical Module — Zero Duplicate `xirr` APIs):**
  - **XIRR / MWR (Money-Weighted Return):** Solve $\sum_i \frac{CF_i}{(1 + r)^{(t_i - t_0)/365}} = 0$ via bracketed Brent/Newton solver with `Decimal` cashflows converted at terminal precision. Explicitly raises `NoSignChangeError` if all flows share a sign, `MultipleRootsWarning` if sign changes > 2, and `NonConvergenceError` if no root in `[-0.9999, 100.0]`.
  - **CAGR:** $(V_{\text{end}} / V_{\text{start}})^{365 / \text{days}} - 1$ (valid only without interim cashflows; labelled clearly).
  - **TWR (Time-Weighted Return):** Chain-link sub-period returns split at every external cashflow date: $R_{\text{TWR}} = \prod_k \frac{V_{k,\text{end}} - CF_k}{V_{k,\text{start}}} - 1$ (zero-capital gaps handled explicitly by resetting period chain, matching the good pattern verified in `Vibe-Trading/agent/src/portfolio/journal_returns.py`).

### 8.4 Three-Way Reconciliation Workflow
```text
Internal Ledger (transactions -> holdings)
   <── compare by (ISIN / symbol, account/folio) ──>
Broker Holdings (Groww CSV / optional trial API)
   <── compare by (ISIN / folio, units, closing date) ──>
Depository / RTA Statement (CAMS / KFintech / NSDL / CDSL CAS)
```
Produces a `reconciliation_runs` report categorizing each mismatch:
- `MATCHED` (within `0.001` MF units / `0.00` equity shares / `₹0.05` rounding tolerance).
- `MISSING_TXN` (e.g., forgotten SIP, dividend, or switch not yet imported).
- `CORP_ACTION_PENDING` (integer/fractional ratio jump matching a split/bonus).
- `FOLIO_DRIFT` (broker vs RTA unit discrepancy requiring manual inspection).
- `COST_BASIS_DIFF` (average price drift due to FIFO vs broker weighted-average display convention).

---

## 9. Backtesting & Quantitative Research Architecture

> **Isolation Guarantee:** The backtesting engine runs strictly against local Parquet historical data and simulated cash ledgers. It imports **zero** broker connector or credential modules and is structurally disconnected from any external account.

### 9.1 Core Pipeline
1. **Historical Data Layer (Parquet):** Partitioned by `{market}/{adjustment}/{symbol}.parquet` (`raw` and `adjusted` stored separately — never silently mixed!). Verified SHA-256 checksum recorded in `historical_prices`.
2. **Strategy Definition (Declarative Config):** JSON/YAML strategy specs (e.g., SMA crossover, momentum rotation, Nifty 50/Gold/Debt asset allocation, MF step-up SIP) + sandboxed pure-Python signal interface with explicit parameter bounds and lookback window.
3. **Portfolio Simulation Engine:**
   - **India Cash-Equity Rules** (adapted conceptually from `Vibe-Trading`'s `IndiaEquityEngine`): T+1 delivery constraint (cannot sell same-bar buy), no overnight shorting by default, configurable circuit bands (`2/5/10/20%`), 1-share lot rounding.
   - **Versioned Cost Stack Config (Not Hardcoded Magic Numbers):** Brokerage, bilateral STT (delivery default 0.1%), exchange txn charge, SEBI turnover fee, buy-only stamp duty (0.015%), GST (18% on brokerage + txn + SEBI), flat sell DP charge, plus configurable slippage (e.g., 5–20 bps retail).
   - **Mutual Fund SIP Mode:** Monthly/weekly purchase dates, NAV allotment lag (T+0/T+1 cutoff awareness), TER drag (when modelling gross vs net), exit load schedule (e.g., 1% if redeemed < 365 days), and Indian STCG/LTCG tax drag simulation option.
4. **Validation & Stress Testing:**
   - **Benchmark Comparison:** Relative return, alpha, beta, tracking error, information ratio vs Nifty 50 / Nifty 500 / S&P 500 / BTC.
   - **Train / OOS & Walk-Forward Validation:** Mandatory chronological split (e.g., 70% IS / 30% OOS) and rolling walk-forward windows. Reviewer flags any single-period backtest as `OVERFITTING_UNMEASURED`.
   - **Monte Carlo Simulations:** ≥ 10,000 paths (GBM + block bootstrap preserving autocorrelation/fat tails), outputting percentile bands (`p5/p25/p50/p75/p95`), probability of loss, and expected drawdown — never leaking giant path matrices into LLM prompts.
5. **Risk & Performance Metrics** (loss magnitudes strictly positive, guaranteeing `CVaR >= VaR`):
   - **CAGR**, **Annualized Volatility**, **Downside Deviation**, **Sharpe Ratio** (+ bootstrap 95% CI), **Sortino Ratio**, **Calmar Ratio**.
   - **Drawdown Analysis:** Max drawdown, peak/trough/recovery dates, top-5 drawdown episodes, Ulcer Index.
   - **Tail Risk:** Historical & parametric **VaR** (95%, 99%), **Conditional VaR (CVaR / Expected Shortfall)**, optional GPD tail fitting when sample size allows (`n >= 500`).

### 9.2 Bias Prevention Controls
| Bias Type | Concrete Safeguard in RIAAN |
|---|---|
| **Look-Ahead Bias** | Strict causal bar iterator: signal at close of bar `T` executes **only** at open/close of bar `T+1`; indicators strictly compute on `[:T+1]`; fundamentals gated by `filing_published_date`, never period-end date; automated unit test mutates prices after `T` and asserts decisions at `<= T` are bit-identical! |
| **Survivorship Bias** | Universe snapshots track `delisting_date` when available. Because free public feeds (e.g., `yfinance`, current Nifty constituents) **lack complete delisted Indian history**, every backtest run on a non-point-in-time universe MUST emit a persistent `SURVIVORSHIP_BIAS_WARNING` banner in both report & Independent Reviewer verdict. |
| **Liquidity / Capacity Bias** | Optional participation cap (e.g., max order ≤ 5%–10% of 20-day ADV); warns on illiquid small-caps/ETFs. |
| **Data Snooping / Overfitting** | Tracks parameter count vs independent observations (`>= 50` samples/parameter rule of thumb) and flags parameter sensitivity (±10% perturbation Sharpe drift) + records `trials_count` for multiple-testing awareness. |
