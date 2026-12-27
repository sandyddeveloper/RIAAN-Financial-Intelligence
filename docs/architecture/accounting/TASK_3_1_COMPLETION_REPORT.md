# RIAAN Wealth — Task 3.1 Completion Report

> **Task:** 3.1 — Portfolio Accounting Engine: Architecture, Domain Model & Database Design
> **Repository:** `sandyddeveloper/RIAAN-Financial-Intelligence`
> **Baseline Commit Verified:** `ebfc450752e799451eaa3132e582ab6ad5e6a884` (`main`)
> **Status:** Revision 3 (All 3 Rev 2 Blockers & Minor Cleanups Resolved) — Awaiting Final Sign-Off for Task 3.2

---

## 1. Explicit Scope Confirmation

- **ZERO** SQLAlchemy accounting models created.
- **ZERO** Alembic migrations created or modified.
- **ZERO** accounting services, API endpoints, or calculation code written.
- **ZERO** modifications to existing authentication, security, middleware, or the **7 existing foundation tables**.
- **ZERO** AI agents, Ollama integration, Redis, Celery, broker trading APIs, or order execution functionality added.
- All changes are strictly documentation files under `docs/architecture/accounting/`.

---

## 2. Revision 3 — Rev 2 Review Blockers & Minor Cleanups Resolved

| # | Rev 2 Finding | Severity | Resolution Applied | Updated Document(s) |
|---|---|---|---|---|
| **B1** | Corporate-action `preview_sha256` checked old stored hash, not current ledger state | **Blocker** | Defined exact canonical hash payload (event version/params, ownership scope, `eligible_quantity`, `eligible_cost_basis_base`, `affecting_txn_count`, `last_affecting_txn_id`, `last_affecting_sequence_no`, accounting rules, duplicate check, outputs). At **both Approval and Commit**, acquire portfolio advisory lock, recompute live state hash, and enforce three-way match (`submitted == stored == live`); mismatch returns `409 STALE_CORPORATE_ACTION_PREVIEW`. Added `corporate_action_updated_at` on `corporate_action_applications`. | `CORPORATE_ACTIONS_DESIGN.md` §3.5, `ACCOUNTING_DATABASE_SCHEMA.md` §3.10, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-9) |
| **B2** | Settlement-date calculation skipped weekends only without exchange holiday calendar | **Blocker** | Added `transactions.settlement_status` (`CONFIRMED`, `INFERRED_CALENDAR`, `UNCONFIRMED`) with bi-directional null check (`UNCONFIRMED ⇔ settlement_date IS NULL`). Strict priority: (1) broker statement / T+0 (`CONFIRMED`), (2) verified exchange holiday calendar (`INFERRED_CALENDAR`), (3) unknown (`UNCONFIRMED`, `NULL` date — never weekend-only math or `COALESCE(settlement_date, trade_date)`!). Added `unconfirmed_receivable`, `unconfirmed_payable`, `unconfirmed_balance` to `cash_balances` with exact identities; `REVERSAL` inherits `settlement_status`. | `ACCOUNTING_DOMAIN_MODEL.md` §6, `ACCOUNTING_DATABASE_SCHEMA.md` §3.6 & §3.12, `DATA_INGESTION_AND_RECONCILIATION.md` §5, `ACCOUNTING_ENGINE_ARCHITECTURE.md` §4.3, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-17) |
| **B3** | Fee-journal deferred trigger must reconcile aggregates, types, currency, gas & reversals | **Blocker** | Added `capitalized_fee_amount` / `capitalized_fee_base_amount` on `transaction_entries` (with CHECK constraints). Expanded `trg_txn_fees_reconcile` to enforce in PostgreSQL: (1) exact `entry_account_type` mapping, (2) currency/base-currency + `round_half_even_6()`, (3) **aggregate** `SUM(fee)` grouped by `journal_entry_id` (prevents ₹40+₹40 vs ₹100 mismatch & unitemized `EXPENSE_FEE`/`EXPENSE_TAX`), (4) exact capitalized-fee allocation, (5) header rollups, (6) crypto gas disposal leg, and (7) exact reversal fee mirroring (`orig_fee.transaction_id = parent.reverses_txn_id`, identical fields/instrument qty, count match). | `ACCOUNTING_DATABASE_SCHEMA.md` §3.7–3.8, `TRANSACTION_TAXONOMY.md` §2.9–2.10, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-16) |
| **M1** | `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` heading said `12 Core + 3 Operational` | Minor | Updated heading to `18 Enforced Invariants: I-1 to I-18`. | `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` |
| **M2** | Stale `§3.19` references to deferred `tax_lots` | Minor | Updated to `§3.20` in both files. | `ACCOUNTING_DATABASE_SCHEMA.md`, `COST_BASIS_AND_PNL.md` |
| **M3** | `fee_currency` wording mismatch in domain model | Minor | Changed `fee_currency` → `currency` matching `transaction_fees.currency`. | `ACCOUNTING_DOMAIN_MODEL.md` |
| **M4** | `allows_short = true` vs `position_snapshots CHECK (quantity >= 0)` | Consistency | Explicitly deferred short/liability positions in Task 3.2; added `CHECK (allows_short = false)` on `financial_instruments` so schema, `position_snapshots`, and **I-2** are 100% consistent. | `ACCOUNTING_DATABASE_SCHEMA.md` §3.4 & §3.13, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-2) |

### Prior Revision 2 Corrections (Already Verified)

| # | Review Finding | Severity | Resolution Applied | Updated Document(s) |
|---|---|---|---|---|
| **1** | Database ownership chain gap (`accounts` → `portfolios`, plus other user-owned tables) | **Critical** | Added `UNIQUE(id, user_id)` on `portfolios`; composite FK `(portfolio_id, user_id) -> portfolios(id, user_id)` on `accounts`, `external_imports`, `portfolio_valuations`, `reconciliation_records`; composite FK `(account_id, user_id, portfolio_id)` on `transactions`, `corporate_action_applications`, `dividend_records`, `cash_balances`, `position_snapshots`, and optional refs; carried `portfolio_id` on `import_records`; added composite FKs on `reverses_txn_id`, `import_id`, `import_record_id`, `corporate_action_application_id`, `posted_txn_id`, `resolution_txn_id`, `matched_external_txn_id`, `reversal_txn_id`; added DB ownership trigger note for unchanged Task 2 `broker_connections`. | `ACCOUNTING_DATABASE_SCHEMA.md`, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-11) |
| **2** | Global `corporate_actions.status` cannot track per-account application | **Critical** | Renamed global field to `corporate_actions.event_status` (`announced`/`verified`/`cancelled`/`superseded`); added core table #19 **`corporate_action_applications`** with per-account status machine, `preview_snapshot_json`/`preview_sha256`, `duplicate_check_status`, `matched_external_txn_id`, `attempt_count`, `reversal_correlation_id`/`reversal_txn_id`, partial unique `uq_ca_app_one_active`, and FK from `transactions.corporate_action_application_id`. | `ACCOUNTING_DATABASE_SCHEMA.md` §3.9–3.10, `CORPORATE_ACTIONS_DESIGN.md`, `ACCOUNTING_DOMAIN_MODEL.md` §7, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-18) |
| **3** | Fee-to-journal consistency underspecified | **Important** | Added `journal_entry_id` (composite FK → `transaction_entries(id, transaction_id)`) and `reverses_fee_id` on `transaction_fees`; added `total_fees_base`/`total_taxes_base` derived rollups on `transactions`; specified deferred trigger `trg_txn_fees_reconcile`, capitalized-fee non-double-counting rule, crypto third-asset gas disposal journal entries, and reversal fee mirroring rules. | `TRANSACTION_TAXONOMY.md` §2.9–2.10, `ACCOUNTING_DATABASE_SCHEMA.md` §3.6 & §3.8, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-16) |
| **4** | Trade-date vs settlement-date cash projections underspecified | **Important** | Defined trade-date position recognition + settlement-date cash buckets on `cash_balances` (strengthened in Rev 3 with `settlement_status` + `unconfirmed_*`), reversal date inheritance, timing vs out-of-order negative cash warnings, and basis-matched broker reconciliation. | `ACCOUNTING_DOMAIN_MODEL.md` §6, `ACCOUNTING_DATABASE_SCHEMA.md` §3.12, `DATA_INGESTION_AND_RECONCILIATION.md` §5, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-17) |
| **5a** | TWR external cash-flow timing & same-day flows | Improvement | Standardized end-of-day flow convention, same-day netting formula, first-day inflow (`V_start = 0`), and mid-period full-withdrawal reset. | `COST_BASIS_AND_PNL.md` §6.3 |
| **5b** | `is_reversal` / `txn_type='REVERSAL'` consistency | Improvement | Added bi-directional PostgreSQL `CHECK` constraint locking `txn_type='REVERSAL' ⇔ is_reversal=true ⇔ reverses_txn_id IS NOT NULL ⇔ notes` + no reversal of a reversal. | `ACCOUNTING_DATABASE_SCHEMA.md` §3.6, `TRANSACTION_TAXONOMY.md` §2.9, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-3) |
| **5c** | Deterministic same-day occurrence matching | Improvement | Defined exact grouping/sort/index rules comparing file count `F` vs committed count `E` (`1..E` = `DUPLICATE_EXACT`, `>E` = `DUPLICATE_SUSPECTED` when `E > 0`). | `DATA_INGESTION_AND_RECONCILIATION.md` §3 |
| **5d** | Decimal rounding & residual handling per boundary | Improvement | Added §4.3 boundary table (`prec=34`, `transaction_entries` residual booking, `position_snapshots` full-exit sweep, display-only `avg_cost`, `2 dp` UI-only formatting). | `ACCOUNTING_ENGINE_ARCHITECTURE.md` §4.3 |
| **5e** | Completion report table count inconsistency | Improvement | Updated **all** docs to the exact Rev 2/3 count: **19 core accounting tables + 2 deferred extension tables (`tax_lots`, `tax_lot_disposals`)** alongside **7 untouched Task 2 foundation tables**. | All affected docs |

---

## 3. Files Created / Updated

| # | Path | Purpose |
|---|---|---|
| 1 | [`ACCOUNTING_ENGINE_ARCHITECTURE.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_ENGINE_ARCHITECTURE.md) | Modular architecture inside Task 2 monolith, Mermaid diagram (19 core tables), Task 2 reuse map, Decimal & projection-boundary rounding policy (§4.3), concurrency strategy, trade-offs. |
| 2 | [`ACCOUNTING_DOMAIN_MODEL.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_DOMAIN_MODEL.md) | 5 bounded contexts, immutable value objects, 7 asset-class rules, trade-date vs settlement-date accounting (§6), `CorporateActionApplication` aggregate (§7). |
| 3 | [`ACCOUNTING_DATABASE_SCHEMA.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_DATABASE_SCHEMA.md) | Complete PostgreSQL 16 + SQLAlchemy 2.x schema blueprint: ER diagram, 7 untouched foundation tables, **19 core accounting tables** (full composite ownership FKs) + **2 deferred extension tables**. |
| 4 | [`TRANSACTION_TAXONOMY.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/TRANSACTION_TAXONOMY.md) | 16 canonical transaction types, double-entry journal templates, bi-directional `REVERSAL` rules (§2.9), mandatory fee-to-journal & crypto-gas consistency rules (§2.10), external CF separation. |
| 5 | [`COST_BASIS_AND_PNL.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/COST_BASIS_AND_PNL.md) | FIFO vs WAC vs Spec-ID, tax vs performance basis separation, extensible tax-lot hook, P&L + FX decomposition, XIRR/CAGR/TWR (EOD timing + same-day netting)/MWR, CA verification list. |
| 6 | [`CORPORATE_ACTIONS_DESIGN.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/CORPORATE_ACTIONS_DESIGN.md) | Global `event_status` vs per-account `corporate_action_applications` state machine, fractional/cash-in-lieu, per-account CAS duplicate prevention, preview SHA-256 verification. |
| 7 | [`DATA_INGESTION_AND_RECONCILIATION.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/DATA_INGESTION_AND_RECONCILIATION.md) | Staged pipeline, Fernet vault with key separation, deterministic overlapping-file occurrence matching, 3-way reconciliation with basis-matched cash comparison. |
| 8 | [`MARKET_VALUATION_DESIGN.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/MARKET_VALUATION_DESIGN.md) | Zero-cost source hierarchy, bounded lookback, staleness thresholds, `COMPLETE`/`ESTIMATED`/`INCOMPLETE` completeness semantics, never-fabricate rule. |
| 9 | [`ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md) | 18 enforced invariants (I-1 to I-18) covering DB triggers, composite ownership FKs, fee-journal sync, settlement cash buckets, CA per-account isolation, and offline PG16 test matrix. |
| 10 | [`TASK_3_1_COMPLETION_REPORT.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/TASK_3_1_COMPLETION_REPORT.md) | This summary report (Revision 2). |

---

## 4. Database Schema Summary (Rev 2)

- **7 Existing Foundation Tables (Preserved Unchanged):** `users`, `user_settings`, `auth_sessions`, `broker_connections`, `data_providers`, `audit_events`, `system_config`.
- **19 New Core Accounting Tables (Task 3.2 Migration `0002_accounting_core`):**
  - *Containers & Reference (5):* `portfolios`, `accounts`, `asset_categories`, `financial_instruments`, `instrument_identifiers`
  - *Immutable Ledger & Corporate Actions (6):* `transactions`, `transaction_entries`, `transaction_fees`, `corporate_actions`, `corporate_action_applications`, `dividend_records`
  - *Projections & Market Valuation (5):* `cash_balances`, `position_snapshots`, `price_history`, `currency_exchange_rates`, `portfolio_valuations`
  - *Ingestion & Reconciliation (3):* `external_imports`, `import_records`, `reconciliation_records`
- **2 Deferred Extension Tables (Deferred to Task 7 — Zero Ledger Rewrite):** `tax_lots`, `tax_lot_disposals`.

---

## 5. Approved Preliminary Product Decisions (Locked In)

1. **Negative cash during out-of-order imports:** Allow with warning (`NEGATIVE_SETTLED_UNSETTLED_TIMING` vs `NEGATIVE_CASH_OUT_OF_ORDER`); flag in `reconciliation_records`.
2. **Tax-lot tables (`tax_lots`, `tax_lot_disposals`):** Deferred to Task 7; extension points preserved.
3. **Initial portfolio setup:** One default portfolio created on onboarding on a multi-portfolio-capable schema.
4. **CAS vault encryption:** Fernet encryption with documented backup/recovery procedure; master key **never** stored beside encrypted vault files.
5. **Existing `audit_events`:** Reused unchanged (`'user'`, `'system'`, `'scheduler'`, `'security'`).
6. **Accounting ledger:** Immutable double-entry ledger inside modular monolith (no microservices, no Redis/Celery, strictly read-only).

---

## 6. Unresolved Tax Assumptions Requiring CA Confirmation

1. **Income-tax Act, 2025 transition (effective 1 Apr 2026):** Exact section mapping replacing 1961 Act sections (`45(2A)`, `111A`, `112A`, `50AA`, `94(8)`, `115BBH`, `194S`, `194K`→`393`).
2. **Crypto / VDA rules:** Deductibility and disposal treatment of trading fees/GST/blockchain gas fees under `115BBH` / 2025 equivalent, and per-wallet vs global FIFO lot matching.
3. **International MF taxation & Rule 115 FX rate:** Classification of offshore funds & exact ITR FX reference source (SBI TT Buying Rate vs RBI/FBIL).
4. **MF holding-period start date & demerger ratios:** Allotment date vs trade date for MF tax lots; official Section `47(vid)` / 2025 Act demerger cost-allocation notice.

---

## 7. Existing Architecture Conflicts Reconciled

1. `audit_logs` (Task 1) vs `audit_events` (Task 2) → reuse `audit_events` unchanged.
2. Flat single-entry `transactions` (Task 1) → upgraded to double-entry (`transactions` + `transaction_entries` + `transaction_fees`).
3. Browser React/Vite dashboard + required Redis (Task 1) → superseded by approved native desktop + mobile direction, Redis optional/disabled.
4. `user_settings.base_currency` without FK → preserved untouched; uppercase ISO-4217 checks on new tables.
5. Task 2.2 rejected-auth audit rollback limitation → ingestion commits failure state + `audit_events` before returning HTTP errors.
6. `broker_connections` lacks `UNIQUE(id, user_id)` → left untouched; same-`user_id` ownership enforced by `BEFORE INSERT OR UPDATE` triggers in `0002_accounting_core` + service checks.

---

## 8. Recommended Task 3.2 Implementation Sequence (Post-Approval)

1. Domain value objects (`Money`, `Quantity`, `ExchangeRate`, `Ratio`, `SourceProvenance`, `DataFreshness`, `Decimal(prec=34)`) & domain exceptions.
2. SQLAlchemy 2.x models & Alembic migration `0002_accounting_core` (**19 core tables**, seeded `asset_categories`, composite ownership FKs, `broker_connection_id` ownership triggers, deferred balance & fee-journal triggers, immutability triggers, bi-directional `REVERSAL` check, zero-float introspection test).
3. Immutable double-entry ledger service (`post_transaction`, `post_reversal`, `post_adjustment`) with per-portfolio advisory lock, fee/gas consistency, inherited reversal dates, and `audit_events`.
4. Deterministic projection & full-replay rebuild engine (`cash_balances` trade-date + settlement-date buckets, `position_snapshots` with full-exit sweep).
5. Corporate actions processor using `corporate_actions` (`event_status`) + per-account `corporate_action_applications` (preview SHA-256, duplicate check, retry, reversal).
6. Market valuation resolver & canonical XIRR/CAGR/TWR/MWR solvers.
7. Fernet vault wrapper (key separation), staged `external_imports` / `import_records` with occurrence-index dedup, generic CSV parser, and basis-matched 3-way reconciliation engine.
8. Read-only + controlled import `/api/v1/*` APIs (`Depends(get_db_session, scope="function")`, strict `user_id` scoping, stringified Decimals, OpenAPI docs).
9. Full offline unit, golden-master, property-based, PG16 integration/concurrency, composite-FK isolation, fee-journal, T+1 settlement, and log-redaction test suites.
