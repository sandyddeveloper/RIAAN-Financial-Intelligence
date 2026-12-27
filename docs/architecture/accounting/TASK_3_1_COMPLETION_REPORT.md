# RIAAN Wealth — Task 3.1 Completion Report

> **Task:** 3.1 — Portfolio Accounting Engine: Architecture, Domain Model & Database Design
> **Repository:** `sandyddeveloper/RIAAN-Financial-Intelligence`
> **Baseline Commit Verified:** `ebfc450752e799451eaa3132e582ab6ad5e6a884` (`main`)
> **Status:** Complete — Awaiting Explicit Human Review & Approval Before Task 3.2

---

## 1. Explicit Scope Confirmation

- **ZERO** SQLAlchemy accounting models created.
- **ZERO** Alembic migrations created or modified.
- **ZERO** accounting services, API endpoints, or calculation code written.
- **ZERO** modifications to existing authentication, security, middleware, or the **7 existing foundation tables**.
- **ZERO** AI agents, Ollama integration, Redis, Celery, broker trading APIs, or order execution functionality added.
- **ZERO** git commits or pushes performed.
- All changes are strictly documentation files under `docs/architecture/accounting/`.

---

## 2. Files Created

| # | Path | Purpose |
|---|---|---|
| 1 | [`ACCOUNTING_ENGINE_ARCHITECTURE.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_ENGINE_ARCHITECTURE.md) | Modular architecture inside Task 2 monolith, Mermaid component diagram, Task 2 reuse map, Decimal/rounding policy, concurrency strategy, Task 1 reconciliation, trade-offs. |
| 2 | [`ACCOUNTING_DOMAIN_MODEL.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_DOMAIN_MODEL.md) | 5 bounded contexts, immutable value objects, aggregates/lifecycles, asset-class accounting rules for all 7 asset classes, domain edge cases. |
| 3 | [`ACCOUNTING_DATABASE_SCHEMA.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_DATABASE_SCHEMA.md) | Complete PostgreSQL 16 + SQLAlchemy 2.x schema blueprint: ER diagram, Task 1→3.1 mapping, 7 untouched foundation tables, 19 core accounting tables + 1 deferred tax-lot extension (`tax_lots`/`tax_lot_disposals`). |
| 4 | [`TRANSACTION_TAXONOMY.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/TRANSACTION_TAXONOMY.md) | All 16 canonical transaction types + Indian MF subtypes (`SIP`, `SWITCH`, `IDCW`), double-entry journal templates, effect matrix, external cash flow vs investment return separation. |
| 5 | [`COST_BASIS_AND_PNL.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/COST_BASIS_AND_PNL.md) | FIFO vs WAC vs Specific-ID comparison, per-asset-class defaults, tax vs performance basis split, extensible tax-lot hook, P&L + FX decomposition, XIRR/CAGR/TWR/MWR formulas, CA verification list. |
| 6 | [`CORPORATE_ACTIONS_DESIGN.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/CORPORATE_ACTIONS_DESIGN.md) | Traceable design for splits, bonus, dividends, DRIP/IDCW reinvest, mergers, demergers, rights issues, symbol/ISIN changes; fractional/cash-in-lieu & duplicate-with-CAS safeguards. |
| 7 | [`DATA_INGESTION_AND_RECONCILIATION.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/DATA_INGESTION_AND_RECONCILIATION.md) | Staged pipeline for Groww CSV/XLSX/PDF, CAMS/KFintech/NSDL/CDSL CAS PDFs, generic CSV/XLSX, future read-only broker APIs; Fernet vault storage, two-layer dedup, partial failure handling, 3-way reconciliation. |
| 8 | [`MARKET_VALUATION_DESIGN.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/MARKET_VALUATION_DESIGN.md) | Zero-cost source hierarchy per asset class, deterministic lookup algorithm, staleness thresholds, `COMPLETE`/`ESTIMATED`/`INCOMPLETE` completeness semantics, never-fabricate rule, attribution JSON contract. |
| 9 | [`ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md) | 12 mandatory financial invariants + 3 operational invariants with DB/service/test enforcement mapping, golden-master scenarios, property-based & PG16 concurrency tests, offline `pytest-socket` policy. |
| 10 | [`TASK_3_1_COMPLETION_REPORT.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/TASK_3_1_COMPLETION_REPORT.md) | This summary report. |

---

## 3. Summary of Key Architecture Decisions

1. **Double-Entry Immutable Ledger** (`transactions` + `transaction_entries` + `transaction_fees`) replaces Task 1's flat single-entry draft, enforcing `SUM(DR) = SUM(CR)` via a PostgreSQL deferred constraint trigger and blocking `UPDATE`/`DELETE` via immutability triggers.
2. **Strict `Decimal` / `NUMERIC` Arithmetic:** `NUMERIC(24,6)` fiat, `NUMERIC(28,12)` quantities, `NUMERIC(24,10)` prices/NAVs, `NUMERIC(20,10)` FX rates/ratios; `Decimal(prec=34, ROUND_HALF_EVEN)` internally; decimal strings over JSON APIs; zero float columns.
3. **Separate Performance vs Tax Cost Basis:** Default Weighted Average Cost (matching Groww/broker UIs) for performance display, extensible **FIFO `tax_lots` / `tax_lot_disposals`** design for Indian tax capital gains — zero ledger rewrite required later.
4. **Native-Only Local Modular Monolith:** Fits directly into Task 2's FastAPI + PostgreSQL 16 app (no Redis, no Celery, no microservices, no browser dashboard). Reuses `Base`, `UtcTimestampMixin`, `Depends(get_db_session, scope="function")`, `append_audit_event()`, `SecretCipher`, `mask_reference()`, `redact_data()`, and `assert_read_only_operation()`.
5. **Composite Ownership Isolation:** `user_id` scoping on every user-owned table plus composite FK `(account_id, user_id, portfolio_id)` on `transactions` prevents cross-user/cross-portfolio corruption even at the database level.
6. **Decoupled Staged Ingestion & 3-Way Reconciliation:** All external files encrypted at rest in a local Fernet vault; CAS PDF passwords live only in memory; partial failures and unmatched records are preserved transparently — never silently discarded.
7. **Zero Fabricated Prices:** Missing price or FX rate yields `NULL` market value, `valuation_status = 'INCOMPLETE'`, and `NULL` XIRR/TWR (while exposing clearly labeled `valued_market_value`).

---

## 4. Database Schema Summary

- **7 Existing Foundation Tables (Preserved Unchanged):** `users`, `user_settings`, `auth_sessions`, `broker_connections`, `data_providers`, `audit_events`, `system_config`.
- **18 New Core Accounting Tables (Designed for Task 3.2):**
  - *Containers & Reference (5):* `portfolios`, `accounts`, `asset_categories`, `financial_instruments`, `instrument_identifiers`
  - *Immutable Ledger (5):* `transactions`, `transaction_entries`, `transaction_fees`, `corporate_actions`, `dividend_records`
  - *Projections & Market Valuation (5):* `cash_balances`, `position_snapshots`, `price_history`, `currency_exchange_rates`, `portfolio_valuations`
  - *Ingestion & Reconciliation (3):* `external_imports`, `import_records`, `reconciliation_records`
- **2 Deferred Phase 3.x / Task 7 Extension Tables (Documented, Zero Ledger Rewrite):** `tax_lots`, `tax_lot_disposals`.

---

## 5. Existing Architecture Conflicts Discovered & Reconciled

1. **`audit_logs` (Task 1) vs `audit_events` (Task 2):** Task 1 used `BIGSERIAL PK` and actor `'agent'`; Task 2 implemented `audit_events` with `UUID PK`, `seq BIGINT UNIQUE`, and `actor_type IN ('user','system','scheduler','security')`. **Resolution:** Reuse `audit_events` untouched; trusted import/reconcile/CA processes use `'system'`/`'scheduler'`.
2. **Flat Single-Entry vs Double-Entry Ledger:** Task 1 `RIAAN_DATABASE_BLUEPRINT.md` drafted a flat `transactions` table without `portfolios`, `accounts`, `transaction_entries`, `transaction_fees`, or `cash_balances`. **Resolution:** Upgraded to normalized double-entry design.
3. **Browser Web App + Required Redis (Task 1) vs Native Clients + Optional Redis (Task 2/2.1):** **Resolution:** Follow approved Task 2/2.1 direction (desktop + mobile native clients, no browser dashboard, Redis disabled by default).
4. **`user_settings.base_currency` without FK:** `VARCHAR(3)` with length check only and no `currencies` table. **Resolution:** Preserve `user_settings` untouched; enforce uppercase ISO-4217 checks on all new accounting tables.
5. **Task 2.2 Rejected-Auth Audit Rollback Limitation:** Raising inside `get_db_session()` rolls back audit events written in the same transaction. **Resolution:** Task 3.2 ingestion service must explicitly commit `external_imports.status='FAILED'` + failure `audit_events` before returning HTTP errors.
6. **Task 1 Table Renaming:** `instruments`→`financial_instruments`, `market_prices`/`historical_prices`/`nav_history`→`price_history`, `fx_rates`→`currency_exchange_rates`, `cas_imports`→`external_imports`+`import_records`, `reconciliation_runs`→`reconciliation_records`, `holdings`→`position_snapshots`, `portfolio_snapshots`→`portfolio_valuations`.
7. **MFCentral API Note (Task 1):** Third-party claims of API shutdown conflict with active portal references; primary discovery relies on local parsing of user-uploaded CAMS/KFintech mailback CAS PDFs.

---

## 6. Security Considerations

- Strictly read-only: zero trading/order/SIP/transfer endpoints or capabilities; guarded by `assert_read_only_operation()`.
- Fernet-encrypted raw files in local vault (`0700`/`0600`) + encrypted raw row JSON (`import_records.raw_payload_encrypted`) + encrypted account references (`accounts.external_ref_encrypted`).
- CAS PDF passwords exist **in memory only** — never persisted or logged.
- Extended log-redaction rule: **zero financial amounts, quantities, prices, raw CSV rows, PAN, Aadhaar, BOID, or folio numbers** in logs or audit metadata.
- Strict `user_id` scoping + composite FKs prevent cross-user reads/writes.
- Upload hardening: file size caps, MIME/magic-byte check, ZIP-bomb/row limits, no `.xlsm` macros, sanitized basenames.
- Native desktop/mobile auth (`/auth/native/*`) + `Depends(get_db_session, scope="function")` preserved verbatim.

---

## 7. Unresolved Questions & Tax Assumptions Requiring Confirmation

1. **Income-tax Act, 2025 transition (effective 1 Apr 2026):** Exact section mapping replacing 1961 Act sections (`45(2A)`, `111A`, `112A`, `50AA`, `94(8)`, `115BBH`, `194S`, `194K`→`393`) — **CA verification required**.
2. **Crypto / VDA rules:** Deductibility of trading fees/GST/gas fees under `115BBH` / 2025 equivalent, and per-wallet vs global FIFO lot matching — **CA verification required**.
3. **International MF taxation & Rule 115 FX rate:** Classification of offshore funds & exact ITR FX reference source (SBI TT Buying Rate vs RBI/FBIL) — **CA verification required**.
4. **Product preference — Negative Cash Balances:** Should negative cash during out-of-order imports warn (`default` recommended) or hard-block posting?
5. **Product preference — Exact `tax_lots` Timing:** Include `tax_lots` table in Task 3.2 migration (empty projection ready to populate) OR defer strictly until Task 7?
6. **Product preference — Portfolio Scope:** Confirm single default portfolio initially with multi-portfolio support enabled in schema (recommended).
7. **Product preference — International Mutual Fund Automated Feed:** Verify reliable zero-cost feed in Task 4 or keep manual NAV import as primary.
8. **Product preference — Vault Key Rotation:** Define backup/recovery UX for Fernet master key so users never lose access to encrypted CAS vault files.

---

## 8. Risks & Mitigations

| Risk | Severity | Mitigation |
|---|---|---|
| **Duplicate transactions across Groww CSV + CAMS CAS** | High | Two-layer dedup (`file_sha256` + `dedup_hash`) plus fuzzy cross-source review queue (`DUPLICATE_SUSPECTED`). |
| **Double-applied corporate actions (feed + CAS)** | High | Pre-apply matching check against existing imported `transactions` within `±3` business days + mandatory preview step. |
| **Silent stale/missing price distortion** | High | Nullable `total_market_value` on `INCOMPLETE`, structured `warnings_json`, explicit freshness tags propagated to UI and future AI agents. |
| **Historical ledger tampering / accidental overwrite** | High | PostgreSQL `BEFORE UPDATE OR DELETE` immutability triggers + reversal-only design + hash-chained `audit_events`. |
| **Out-of-order imports causing false oversell errors** | Medium | Staged `import_records` preview sorts chronologically by `(trade_date, txn_type_priority)` before committing (`DEPOSIT`/`BUY`/`SPLIT`/`BONUS` before `SELL`). |
| **Unverified tax logic presented as authoritative** | Medium | Tax policy separated into versioned config stamped `ESTIMATED — CONSULT CA`; zero tax assumptions hardcoded in ledger. |
| **Audit loss on failed import rollback** | Medium | Commit failure status row + `audit_events` before returning HTTP error response. |

---

## 9. Recommended Task 3.2 Implementation Sequence

1. **Domain Value Objects & Exceptions:** `Money`, `Quantity`, `ExchangeRate`, `Ratio`, `SourceProvenance`, `DataFreshness`, `Decimal` context (`prec=34`), domain errors (`UnbalancedJournalError`, `DuplicateTransactionError`, `InsufficientPositionError`, etc.).
2. **SQLAlchemy 2.x Models & Alembic Migration `0002_accounting_core`:** 18 core tables + seeded `asset_categories` (8 rows) + deferred balance trigger + immutability triggers + composite FK + zero-float introspection test.
3. **Immutable Double-Entry Ledger Service:** `post_transaction()`, `post_reversal()`, `post_adjustment()`, per-portfolio advisory lock, `dedup_hash` generator, atomic `audit_events` integration.
4. **Deterministic Projection & Rebuild Engine:** `cash_balances` + `position_snapshots` incremental update and full-replay `rebuild_portfolio()`.
5. **Corporate Actions Processor (Core):** Split, bonus, dividend, DRIP/IDCW reinvest, merger, demerger, rights issue, symbol/ISIN change + dry-run preview + conservation checks.
6. **Market Valuation & Performance Calculators:** Price/NAV/FX resolver with freshness/completeness contract; canonical XIRR, CAGR, TWR, MWR solvers.
7. **Staged Import & 3-Way Reconciliation Foundation:** Encrypted local vault wrapper (`SecretCipher`), `external_imports` + `import_records` state machine, generic CSV parser (Task 4 adds full Groww/AMFI/CASParser adapters), `reconciliation_records` engine.
8. **Read-Only + Controlled Import Accounting APIs (`/api/v1/*`):** `Depends(get_db_session, scope="function")`, strict `user_id` scoping, stringified Decimals, OpenAPI docs, forbidden-operation scan.
9. **Comprehensive Offline Test Suite:** Unit, golden-master fixtures, property-based invariants, PG16 integration/concurrency, security/isolation/log-redaction regression tests.
