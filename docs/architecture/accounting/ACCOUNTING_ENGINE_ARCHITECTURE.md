# RIAAN Wealth — Portfolio Accounting Engine Architecture

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Approved Baseline:** Commit `ebfc450752e799451eaa3132e582ab6ad5e6a884` (`main`)
> **Status:** Proposed Design — Awaiting Human Approval Before Task 3.2
> **Scope Boundary:** Recommendation-only, strictly read-only, zero code/migrations implemented in Task 3.1.

---

## 1. Purpose & Design Goals

The **Portfolio Accounting Engine** (`backend/app/accounting/` in future Task 3.2+) is the authoritative, deterministic financial ledger for RIAAN Wealth. It tracks holdings, cash balances, cost basis, realized/unrealized P&L, corporate actions, income/distributions, currency conversion, and portfolio performance across **seven asset classes** (Indian equities, global equities, Indian mutual funds, international mutual funds, ETFs, cryptocurrency, and cash/equivalents).

### Core Principles

1. **Deterministic Arithmetic (`Decimal` / PostgreSQL `NUMERIC`):** Every monetary value, unit quantity, price, NAV, fee, tax, and exchange rate is represented with Python `decimal.Decimal` and stored as PostgreSQL `NUMERIC(p, s)`. Binary floating-point (`float`, `REAL`, `DOUBLE PRECISION`) is strictly banned from accounting tables, domain calculations, and API serialization of authoritative figures (JSON numbers serialized as exact decimal strings).
2. **Immutable Double-Entry Ledger:** Every financial event writes a balanced `transactions` header plus two or more `transaction_entries` legs (total debits = total credits per currency). Committed rows are **never silently updated or deleted**. Corrections use compensating `REVERSAL` and/or `ADJUSTMENT` transactions linking back to the original transaction ID.
3. **LLM Isolation:** Future AI agents (Tasks 5–6) receive only **read-only, pre-computed snapshots and provenance-tagged metrics** produced by this engine. No LLM may calculate, mutate, or override authoritative portfolio balances, P&L, cost basis, or XIRR.
4. **Strict Read-Only Safety:** Imported broker statements, CAS files, and future read-only broker API syncs are strictly for passive analysis. No trading, order placement, SIP modification, redemption, withdrawal, or fund-transfer capability exists anywhere in this architecture.
5. **Local-First Resource Efficiency:** Runs inside the existing FastAPI modular monolith against PostgreSQL 18 (single-user local host, CPU-only, low RAM, zero Redis/Celery requirement). Client surfaces are the **native desktop app and mobile companion** (no browser-based web dashboard).

---

## 2. Position Inside the RIAAN Modular Monolith

```mermaid
flowchart TB
    subgraph Clients["Native Clients (No Browser Dashboard)"]
        DESK["Desktop App<br/>(/auth/native/*)"]
        MOB["Mobile Companion<br/>(/auth/native/*)"]
    end

    subgraph API["FastAPI Modular Monolith (/api/v1)"]
        AUTH["Existing Auth & RBAC<br/>(deps.py, security.py)"]
        ACCT_API["Accounting API (Task 3.2+)<br/>(strictly read-only + ledger import/reconcile)"]
    end

    subgraph Modules["Internal Domain Modules (No Microservices)"]
        INGEST["Ingestion & Staging<br/>(Groww CSV/XLSX, CAS PDF,<br/>Generic CSV/XLSX, Future Read-Only APIs)"]
        LEDGER["Double-Entry Ledger<br/>(Immutable Transactions,<br/>Entries, Fees, Reversals)"]
        CA["Corporate Actions Processor<br/>(Splits, Bonus, Merger, Demerger,<br/>Rights, Dividends, Symbol Changes)"]
        BASIS["Cost-Basis & P&L Engine<br/>(Performance Basis + Tax-Lot FIFO<br/>Extension Hook)"]
        VAL["Market Valuation Engine<br/>(Price/NAV/FX Lookup,<br/>Freshness & Completeness Tags)"]
        RECON["3-Way Reconciliation Engine<br/>(Ledger vs Broker vs CAS)"]
        PERF["Performance Calculator<br/>(XIRR, CAGR, TWR, MWR)"]
    end

    subgraph Data["Local Persistence"]
        PG[("PostgreSQL 18<br/>7 Foundation Tables (unchanged)<br/>+ 19 Core Accounting Tables")]
        VAULT["Encrypted Document Vault<br/>(Fernet at rest — CAS/Broker files)"]
        PARQUET["Optional Parquet Archive<br/>(Multi-year OHLCV bars, future Task 4/7)"]
    end

    subgraph Shared["Existing Task 2 Core (Reused Directly)"]
        AUDIT["audit.py<br/>append_audit_event() + Hash Chain"]
        CRYPTO["crypto.py<br/>SecretCipher + mask_reference()"]
        LOG["logging.py<br/>redact_data() + No-Finance-Log Policy"]
        GUARD["security.py<br/>assert_read_only_operation()"]
    end

    subgraph FutureAI["Future Read-Only Consumers (Tasks 5–6)"]
        AI["RIAAN Core & Specialist Agents<br/>(Read-Only Facade Only)"]
    end

    DESK & MOB --> AUTH --> ACCT_API
    ACCT_API --> INGEST
    ACCT_API --> LEDGER
    ACCT_API --> VAL
    ACCT_API --> RECON
    ACCT_API --> PERF
    INGEST -->|"Store encrypted raw source"| VAULT
    INGEST -->|"Validated staged records"| LEDGER
    CA -->|"Deterministic journal txns"| LEDGER
    LEDGER --> BASIS
    BASIS --> VAL
    VAL --> PERF
    VAL --> PARQUET
    RECON --> LEDGER
    RECON --> INGEST
    Modules --> PG
    Modules --> AUDIT
    INGEST --> CRYPTO
    Modules --> LOG
    ACCT_API --> GUARD
    AI -.->|"Read-only DTOs + freshness flags"| VAL
    AI -.->|"Read-only DTOs"| PERF
```

### Separation of Concerns

| Boundary | Owns | Explicitly Does NOT Own |
|---|---|---|
| **Ingestion & Staging** | File parsing, encryption into vault, SHA-256 file dedup, schema validation, row normalization, error capture, `import_records` | Calculating cost basis, modifying `cash_balances`, writing committed `transactions` directly without validation gate |
| **Double-Entry Ledger** | Posting balanced `transactions` + `transaction_entries` + `transaction_fees`, reversal linkage, `dedup_hash` idempotency, balance checks | Fetching HTTP prices, parsing PDFs, LLM interpretation |
| **Corporate Actions** | Representing corporate events (`corporate_actions`), generating deterministic journal transactions & lot-adjustment records | Silent in-place editing of historical `BUY` rows |
| **Cost-Basis & P&L** | Consuming ordered ledger events to produce remaining cost basis, realized P&L, unrealized P&L, and future `tax_lots` projections | Mutating original transaction rows |
| **Market Valuation** | Resolving latest/historical price, NAV, crypto spot, and FX rate; stamping `freshness_status` and `valuation_completeness` | Fabricating missing prices, forward-filling indefinitely without flagging |
| **Reconciliation** | Comparing Internal Ledger vs Broker Statements vs CAS Holdings; classifying mismatches in `reconciliation_records` | Auto-silencing discrepancies or auto-deleting unmatched rows |
| **Performance Engine** | Deterministic XIRR, CAGR, TWR, MWR over external cash flows and dated valuations | Treating deposits/withdrawals as investment return |

---

## 3. Reuse of Existing Task 2 / 2.2 Components

No existing Task 2 foundation modules or tables are modified or duplicated. The accounting engine plugs directly into:

| Existing Module | Exact Symbol(s) Reused | How Task 3.2+ Uses It |
|---|---|---|
| [`backend/app/db/base.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/db/base.py) | `Base`, `NAMING_CONVENTION`, `UtcTimestampMixin`, `utc_now` | Shared declarative metadata and constraint naming across all new accounting ORM models. |
| [`backend/app/db/session.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/db/session.py) | `get_db_session()` with `Depends(get_db_session, scope="function")` | Ensures every accounting/import commit finishes **before** the HTTP response returns (same Task 2.2 guarantee). |
| [`backend/app/core/audit.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/core/audit.py) | `append_audit_event()`, `verify_audit_chain()` | Logs every portfolio creation, import commit, transaction posting, reversal, adjustment, corporate-action apply, and reconciliation run inside the hash-chained `audit_events` table. Uses `actor_type='user'` or `'system'` / `'scheduler'`. |
| [`backend/app/core/crypto.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/core/crypto.py) | `SecretCipher`, `mask_reference()` | Encrypts raw CAS/broker source documents in the local vault (or wraps per-file DEKs) and masks folio/demat account references in display DTOs. |
| [`backend/app/core/logging.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/core/logging.py) | `redact_text()`, `redact_data()`, `RedactingJsonFormatter` | Already scrubs secrets, PAN, Aadhaar, NSDL BOID, cards, `folio`, `demat`, `bank_account`, `ifsc`, `upi`. Task 3.2 extends the redaction policy to guarantee zero financial amounts/quantities/CSV rows enter logs. |
| [`backend/app/core/security.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/core/security.py) | `FORBIDDEN_OPERATION_TOKENS`, `ALLOWED_READ_ONLY_CAPABILITIES`, `assert_read_only_operation()` | Guards all new accounting API routes, service method names, and provider capabilities. |
| [`backend/app/core/exceptions.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/core/exceptions.py) | Central exception hierarchy | Adds domain exceptions (e.g., `UnbalancedJournalError`, `DuplicateTransactionError`, `InsufficientPositionError`, `ImmutableRecordError`, `MissingPriceError`). |
| [`backend/app/core/responses.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/core/responses.py) | `ApiResponse`, `ErrorResponse`, `PaginationMeta` | Consistent envelope for all `/api/v1/portfolios/*`, `/transactions/*`, `/valuations/*`, and `/imports/*` endpoints. |
| [`backend/app/api/deps.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/api/deps.py) | `get_auth_context`, `require_owner`, `get_secret_cipher` | Authentication, owner-only write authorization, and strict `user_id` scoping on every query. |

---

## 4. Precision, Decimal & Rounding Policy

### 4.1 Internal Arithmetic Context

- Use a dedicated `decimal.Context(prec=34, rounding=ROUND_HALF_EVEN)` (IEEE 754 decimal128 equivalent) for intermediate multiplications, divisions, FX conversions, and corporate-action ratios — **never** the ambient global default context blindly.
- Never construct `Decimal(float_value)` directly; always construct from `str` (`Decimal("123.45")`), `int`, or SQLAlchemy `Numeric` return values.
- Use `decimal.ROUND_HALF_EVEN` (banker's rounding) for internal calculations and valuation aggregation; use `decimal.ROUND_HALF_UP` only when matching an external broker/RTA statement display convention (and record the rounding residual explicitly as a separate line or `ADJUSTMENT` if exceeding tolerance).

### 4.2 Storage Precision & Quantization Rules

| Category | PostgreSQL Type | Scale | Rationale |
|---|---|---|---|
| Fiat money amounts (`gross`, `net`, `fees`, `tax`, `cost_basis`, `pnl`, `cash`) | `NUMERIC(24, 6)` | 6 dp | Sub-paisa/sub-cent precision during intermediate allocation; formatted to 2 dp (INR/USD/EUR) at presentation. |
| Unit quantities (shares, MF units, ETF units, crypto) | `NUMERIC(28, 12)` | 12 dp | Supports Indian equities (0 dp), US fractional shares (up to 9 dp), Indian MFs (3–4 dp), Bitcoin (8 dp), ETH wei-truncated (12 dp; configurable). |
| Unit prices & NAV | `NUMERIC(24, 10)` | 10 dp | Supports INR MF NAV (4 dp), small-cap crypto prices (8–10 dp), bond prices. |
| FX exchange rates | `NUMERIC(20, 10)` | 10 dp | Accurate bidirectional conversion (e.g., `INR/USD` ≈ `0.0119047619`). |
| Ratios (split, bonus, demerger cost split, percentages) | `NUMERIC(20, 10)` | 10 dp | Exact representation of `3:1`, `1:2`, and demerger percentages summing to `1.0000000000`. |
| Return metrics (`XIRR`, `CAGR`, `TWR`, `MWR`) | `NUMERIC(14, 8)` | 8 dp | e.g., `0.14253678` = `14.253678%`. |

> **Display vs Ledger:** API responses serialize all `NUMERIC` accounting values as **JSON strings** (e.g., `"123456.780000"`) with an accompanying `currency` code so native desktop/mobile clients never suffer IEEE-754 rounding loss during JSON parsing.

### 4.3 Rounding & Residual Handling at Every Projection Boundary

| Boundary | Precision / Scale | Rounding Mode | Residual Policy |
|---|---|---|---|
| **Internal Intermediate Arithmetic** | `Decimal(prec=34)` | `ROUND_HALF_EVEN` | No truncation before final leg quantization. |
| **`transaction_entries` (Posting)** | `NUMERIC(24, 6)` | `ROUND_HALF_EVEN` | Sum-to-zero required per currency and in `base_currency`. Any FX/allocation rounding residual (`≤ 0.01`) is **explicitly booked** to a separate `FX_GAIN_LOSS` or `ADJUSTMENT_SUSPENSE` leg — **never silently dropped**. |
| **`transaction_fees` → Header Rollups** | `NUMERIC(24, 6)` | `ROUND_HALF_EVEN` | `total_fees_base`/`total_taxes_base` are exact sums of `transaction_fees.base_amount`. Cross-currency conversion into `txn.currency` uses `ROUND_HALF_EVEN` to `6 dp`. |
| **`position_snapshots`** | `cost_basis`: `6 dp`; `avg_cost`: `10 dp`; `qty`: `12 dp` | `ROUND_HALF_EVEN` | **`cost_basis` is authoritative.** On full exit (`qty == 0`), remaining `cost_basis` sweeps cleanly to `0.000000` (eliminating `0.000001` dust). `avg_cost` is derived purely for display (`cost_basis / qty`); **never** recompute `cost_basis = avg_cost * qty`! |
| **`cash_balances`** | `NUMERIC(24, 6)` | Exact sum (no re-rounding) | Exact sum of `CASH` journal legs segmented by `trade_date`, `settlement_date`, and `settlement_status` (`CONFIRMED` / `INFERRED_CALENDAR` / `UNCONFIRMED`). |
| **`portfolio_valuations`** | `NUMERIC(24, 6)` | `ROUND_HALF_EVEN` | Aggregated from unrounded-to-2dp `6 dp` component positions and cash balances; `2 dp` currency display formatting happens **only** in desktop/mobile UI. |
| **Returns (`XIRR`, `CAGR`, `TWR`, `MWR`)** | `NUMERIC(14, 8)` | `ROUND_HALF_EVEN` | XIRR root checked back with exact `Decimal` NPV (`|NPV(r)| < 1e-10`). |
| **External Statement Reconciliation** | `±0.001` MF units; `±₹0.01`–`₹1.00` cash/cost | Display-only match tolerance | Differences within tolerance flagged `WITHIN_TOLERANCE` (never silently erased); larger differences stay `DISCREPANCY_OPEN`. |

---

## 5. Transaction Lifecycle & Concurrency Strategy

1. **Transaction Scope:** Every ledger mutation runs inside a single PostgreSQL transaction using `Depends(get_db_session, scope="function")` (no deferred post-response commits).
2. **Per-Portfolio Serialization:** Before posting transactions, reversals, or corporate-action applications, acquire `SELECT pg_advisory_xact_lock(hashtextextended('riaan:portfolio:' || portfolio_id::text, 0))` (or lock the `portfolios` row `FOR UPDATE`) to prevent race conditions on duplicate detection, cash balances, or snapshot sequence ordering.
3. **Failed Audit Persistence Consideration (Task 2.2 Known Limitation):** Raising an exception inside `get_db_session()` rolls back `append_audit_event()` calls made inside the same transaction. For **rejected imports** and **failed validation attempts**, the ingestion service must commit the failure state (`external_imports.status = 'failed'`, `import_records.validation_errors`, and the `audit_events` entry) before returning an HTTP error status — OR use a separate short audit transaction — so security/audit history is never lost on rollback.
4. **Rebuildability:** `position_snapshots`, `cash_balances` (materialized cache), and `portfolio_valuations` are **derived projections** that can be wiped and deterministically recomputed from `transactions` + `transaction_entries` + `price_history` + `currency_exchange_rates`. The source of truth is always the immutable ledger.

---

## 6. Reconciliation with Task 1 Architecture Documents

Task 3.1 intentionally refines and supersedes specific draft details from Task 1 (`docs/architecture/`):

| Area | Task 1 Draft | Task 2/2.2 Approved Reality | Task 3.1 Decision |
|---|---|---|---|
| **Client Surfaces** | React/Vite browser web app + mobile | Native desktop + mobile companion (**no browser dashboard**) | Accounting APIs designed for native clients (`/auth/native/*`, stringified Decimals, pagination, ETag/incremental sync). |
| **Background Infrastructure** | Redis 7 + dedicated worker required | Redis optional & disabled by default; lean local footprint | Accounting runs purely in-process against PostgreSQL 18; no Redis/Celery dependency. |
| **Audit Table** | `audit_logs` (`BIGSERIAL PK`, actor includes `'agent'`) | `audit_events` (`UUID PK`, `seq BIGINT`, actor in `user/system/scheduler/security`) | Reuse `audit_events` unchanged; trusted import/reconcile/CA processes log as `'system'` or `'scheduler'`. |
| **Ledger Shape** | Single flat `transactions` table | Not yet implemented | Upgrade to normalized double-entry: `portfolios` + `accounts` + `transactions` + `transaction_entries` + `transaction_fees` + `cash_balances`. |
| **Entity Naming** | `instruments`, `market_prices`, `historical_prices`, `nav_history`, `fx_rates`, `cas_imports`, `reconciliation_runs`, `holdings`, `portfolio_snapshots` | Not yet implemented | Normalized names per Task 3.1 spec; full mapping table in [`ACCOUNTING_DATABASE_SCHEMA.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_DATABASE_SCHEMA.md). |
| **MFCentral / CAS** | Task 1 noted third-party API uncertainty | N/A | Primary discovery via user-uploaded CAMS/KFintech mailback CAS PDFs parsed locally (zero API cost). |

---

## 7. Key Architectural Trade-Offs

| Decision | Chosen Option | Rejected Alternative | Why Chosen |
|---|---|---|---|
| Ledger model | Double-entry (`transactions` + `transaction_entries`) | Single-entry flat `transactions` | Guarantees conservation of value (`SUM(DR) = SUM(CR)`), cleanly separates cash, fees, taxes, dividends, and asset positions, eliminates ambiguous signs. |
| Multi-currency balance | Separate entry currency + base-currency equivalent columns (`amount`, `base_amount`, `fx_rate_used`) | Converting everything to INR and discarding native currency | Preserves original US equity / crypto economics and enables decomposing total return into asset return vs FX return. |
| Historical prices storage | PostgreSQL `price_history` for active portfolio / recent history + optional Parquet catalog pointer for bulk backtests | Everything only in Postgres OR everything only in Parquet | Keeps daily portfolio valuation fast, transactional, and simple without requiring DuckDB/Polars just to value 30 holdings; leaves clean Parquet path for Task 7 backtesting. |
| Position tracking | Rebuildable `position_snapshots` + `cash_balances` table updated deterministically inside ledger write txn (with full-replay rebuild command) | Pure on-the-fly SQL scan of all historical transactions on every request | Sub-10ms API reads for desktop/mobile dashboards while retaining 100% deterministic rebuildability from immutable ledger. |
| Tax lots | Extensible design separating `transaction_entries` from future `tax_lots` projection table | Hardcoding tax logic into `transactions` rows | Allows supporting FIFO tax capital gains AND weighted-average performance display simultaneously, and updating tax rules across Indian Act changes without migrating the ledger. |
