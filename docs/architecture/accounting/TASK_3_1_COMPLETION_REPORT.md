# RIAAN Wealth — Task 3.1 Completion Report

> **Task:** 3.1 — Portfolio Accounting Engine: Architecture, Domain Model & Database Design
> **Repository:** `sandyddeveloper/RIAAN-Financial-Intelligence`
> **Baseline Commit Verified:** `ebfc450752e799451eaa3132e582ab6ad5e6a884` (`main`)
> **Status:** Revision 4 (Rev 3 Review Blockers B1 & B2 + Label Cleanup Resolved) — Awaiting Focused Final Sign-Off for Task 3.2

---

## 1. Explicit Scope Confirmation

- **ZERO** SQLAlchemy accounting models created.
- **ZERO** Alembic migrations created or modified.
- **ZERO** accounting services, API endpoints, or calculation code written.
- **ZERO** modifications to existing authentication, security, middleware, or the **7 existing foundation tables**.
- **ZERO** AI agents, Ollama integration, Redis, Celery, broker trading APIs, or order execution functionality added.
- All changes are strictly documentation files under `docs/architecture/accounting/`.

---

## 2. Revision 4 — Rev 3 Review Blockers & Label Cleanup Resolved

| # | Rev 3 Finding | Severity | Resolution Applied | Updated Document(s) |
|---|---|---|---|---|
| **B1** | Global `corporate_actions` event row not locked while live `preview_sha256` is recalculated | **Blocker** | Added deterministic lock order held through `COMMIT`: **(1)** `SELECT ... FROM corporate_actions WHERE id = :ca_id FOR SHARE` → **(2)** `pg_advisory_xact_lock` on portfolio. Event edits use `FOR UPDATE` (never taking a portfolio lock, preventing deadlocks), increment `event_version`, and are forbidden once any application is `APPLIED` (mark `superseded` instead). Added `corporate_actions.event_version` & `corporate_action_applications.corporate_action_event_version`. | `CORPORATE_ACTIONS_DESIGN.md` §3.5, `ACCOUNTING_DATABASE_SCHEMA.md` §3.9–3.10, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-9) |
| **B2** | Append-only ledger did not explicitly prevent late `INSERT`s into already-committed transactions | **Blocker** | Added `transactions.created_txid xid8 NOT NULL DEFAULT pg_current_xact_id()` forced by `BEFORE INSERT` trigger `trg_transactions_force_txid`, plus `BEFORE INSERT` sealing triggers `trg_txn_entries_sealed` and `trg_txn_fees_sealed` rejecting any insert where `parent.created_txid <> pg_current_xact_id()`. Requires zero `draft → posted` `UPDATE` exception and blocks even balanced raw SQL late inserts! *(Optional `SECURITY DEFINER` posting function noted as extra defense-in-depth.)* | `ACCOUNTING_DATABASE_SCHEMA.md` §3.6–3.8, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-3) |
| **M1** | Stale Rev 2 wording in `TASK_3_1_COMPLETION_REPORT.md` | Minor | Updated document status, file-table row 10, and Database Schema Summary heading to **Rev 4**; labeled prior Rev 3 / Rev 2 tables clearly as historical review records. | `TASK_3_1_COMPLETION_REPORT.md` |

### Historical — Revision 3 Corrections (Verified in Rev 3 Review)

| # | Rev 2 Finding | Severity | Resolution Applied | Updated Document(s) |
|---|---|---|---|---|
| **B1** | Corporate-action `preview_sha256` checked old stored hash, not current ledger state | **Blocker** | Canonical hash payload binding event version/params, ownership scope, `eligible_quantity`, `eligible_cost_basis_base`, `affecting_txn_count`, `last_affecting_txn_id`, `last_affecting_sequence_no`, rules, duplicate check, outputs; three-way match (`submitted == stored == live`). | `CORPORATE_ACTIONS_DESIGN.md` §3.5, `ACCOUNTING_DATABASE_SCHEMA.md` §3.10, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-9) |
| **B2** | Settlement-date calculation skipped weekends only without exchange holiday calendar | **Blocker** | Added `transactions.settlement_status` (`CONFIRMED`, `INFERRED_CALENDAR`, `UNCONFIRMED`), bi-directional null check, `unconfirmed_*` cash buckets, and inherited reversal status. | `ACCOUNTING_DOMAIN_MODEL.md` §6, `ACCOUNTING_DATABASE_SCHEMA.md` §3.6 & §3.12, `DATA_INGESTION_AND_RECONCILIATION.md` §5, `ACCOUNTING_ENGINE_ARCHITECTURE.md` §4.3, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-17) |
| **B3** | Fee-journal deferred trigger must reconcile aggregates, types, currency, gas & reversals | **Blocker** | Added `capitalized_fee_amount` / `capitalized_fee_base_amount` on `transaction_entries`; expanded `trg_txn_fees_reconcile` to enforce all 7 DB-level invariants including aggregate sums grouped by `journal_entry_id`. | `ACCOUNTING_DATABASE_SCHEMA.md` §3.7–3.8, `TRANSACTION_TAXONOMY.md` §2.9–2.10, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-16) |
| **M1–M4** | Invariants heading, stale `§3.19`, `fee_currency`, `allows_short` | Minor | Updated heading (`I-1 to I-18`), `§3.20` refs, `currency` wording, and `CHECK (allows_short = false)` on `financial_instruments`. | Affected docs |

### Historical — Revision 2 Corrections (Verified in Rev 2 Review)

| # | Initial Review Finding | Severity | Resolution Applied | Updated Document(s) |
|---|---|---|---|---|
| **1** | Database ownership chain gap (`accounts` → `portfolios`, plus other user-owned tables) | **Critical** | Full composite ownership FK chain from `portfolios(id, user_id)` → `accounts(id, user_id, portfolio_id)` → all child tables, plus DB ownership triggers for unchanged Task 2 `broker_connections`. | `ACCOUNTING_DATABASE_SCHEMA.md`, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-11) |
| **2** | Global `corporate_actions.status` cannot track per-account application | **Critical** | Separated global `corporate_actions.event_status` from core table #19 `corporate_action_applications` with partial unique `uq_ca_app_one_active`. | `ACCOUNTING_DATABASE_SCHEMA.md` §3.9–3.10, `CORPORATE_ACTIONS_DESIGN.md`, `ACCOUNTING_DOMAIN_MODEL.md` §7, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-18) |
| **3** | Fee-to-journal consistency underspecified | **Important** | Added `journal_entry_id` composite FK, `reverses_fee_id`, `total_fees_base`/`total_taxes_base`, crypto-gas disposal legs, reversal mirroring. | `TRANSACTION_TAXONOMY.md` §2.9–2.10, `ACCOUNTING_DATABASE_SCHEMA.md` §3.6 & §3.8, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-16) |
| **4** | Trade-date vs settlement-date cash projections underspecified | **Important** | Trade-date position recognition + settlement-date cash buckets + basis-matched broker reconciliation. | `ACCOUNTING_DOMAIN_MODEL.md` §6, `ACCOUNTING_DATABASE_SCHEMA.md` §3.12, `DATA_INGESTION_AND_RECONCILIATION.md` §5, `ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md` (I-17) |
| **5a–5e** | TWR timing, reversal bi-directional check, occurrence dedup, rounding boundaries, table count | Improvement | All resolved across `COST_BASIS_AND_PNL.md`, `TRANSACTION_TAXONOMY.md`, `DATA_INGESTION_AND_RECONCILIATION.md`, `ACCOUNTING_ENGINE_ARCHITECTURE.md`, and schema docs. | Affected docs |

---

## 3. Files Created / Updated

| # | Path | Purpose |
|---|---|---|
| 1 | [`ACCOUNTING_ENGINE_ARCHITECTURE.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_ENGINE_ARCHITECTURE.md) | Modular architecture inside Task 2 monolith, Mermaid diagram (19 core tables), Task 2 reuse map, Decimal & projection-boundary rounding policy (§4.3), concurrency strategy, trade-offs. |
| 2 | [`ACCOUNTING_DOMAIN_MODEL.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_DOMAIN_MODEL.md) | 5 bounded contexts, immutable value objects, 7 asset-class rules, trade-date vs settlement-date accounting (§6), `CorporateActionApplication` aggregate (§7). |
| 3 | [`ACCOUNTING_DATABASE_SCHEMA.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_DATABASE_SCHEMA.md) | Complete PostgreSQL 16 + SQLAlchemy 2.x schema blueprint: ER diagram, 7 untouched foundation tables, **19 core accounting tables** (full composite ownership FKs, `created_txid` sealing triggers, `event_version` + `FOR SHARE` locking) + **2 deferred extension tables**. |
| 4 | [`TRANSACTION_TAXONOMY.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/TRANSACTION_TAXONOMY.md) | 16 canonical transaction types, double-entry journal templates, bi-directional `REVERSAL` rules (§2.9), mandatory fee-to-journal & crypto-gas consistency rules (§2.10), external CF separation. |
| 5 | [`COST_BASIS_AND_PNL.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/COST_BASIS_AND_PNL.md) | FIFO vs WAC vs Spec-ID, tax vs performance basis separation, extensible tax-lot hook (§3.20), P&L + FX decomposition, XIRR/CAGR/TWR (EOD timing + same-day netting)/MWR, CA verification list. |
| 6 | [`CORPORATE_ACTIONS_DESIGN.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/CORPORATE_ACTIONS_DESIGN.md) | Global `event_status`/`event_version` vs per-account `corporate_action_applications`, deterministic `FOR SHARE` → portfolio advisory lock ordering, live-state `preview_sha256`, fractional/cash-in-lieu, per-account CAS duplicate prevention. |
| 7 | [`DATA_INGESTION_AND_RECONCILIATION.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/DATA_INGESTION_AND_RECONCILIATION.md) | Staged pipeline, Fernet vault with key separation, deterministic overlapping-file occurrence matching, 3-way reconciliation with basis-matched cash comparison and `SETTLEMENT_DATE_UNCONFIRMED` warnings. |
| 8 | [`MARKET_VALUATION_DESIGN.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/MARKET_VALUATION_DESIGN.md) | Zero-cost source hierarchy, bounded lookback, staleness thresholds, `COMPLETE`/`ESTIMATED`/`INCOMPLETE` completeness semantics, never-fabricate rule. |
| 9 | [`ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md) | 18 enforced invariants (I-1 to I-18) covering DB triggers, late-`INSERT` sealing, `FOR SHARE` locking, composite ownership FKs, fee-journal sync, settlement cash buckets, CA per-account isolation, and offline PG16 test matrix. |
| 10 | [`TASK_3_1_COMPLETION_REPORT.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/TASK_3_1_COMPLETION_REPORT.md) | This summary report (Revision 4). |

---

## 4. Database Schema Summary (Rev 4)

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
