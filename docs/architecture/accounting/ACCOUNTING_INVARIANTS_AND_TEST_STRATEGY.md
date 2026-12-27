# RIAAN Wealth — Accounting Invariants & Test Strategy

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Rule:** Every invariant below has **defense-in-depth enforcement** (PostgreSQL constraint/trigger + domain service check + automated offline tests).

---

## 1. Mandatory Financial Invariants (18 Enforced Invariants: I-1 to I-18)

| # | Invariant | PostgreSQL Enforcement | Service / Domain Enforcement | Verification Test |
|---|---|---|---|---|
| **I-1** | **Debits and credits balance for every journal transaction** (`SUM(DR) = SUM(CR)` per currency AND in `base_currency`, ≥ 2 legs). | Deferred constraint trigger on `transaction_entries` (`DEFERRABLE INITIALLY DEFERRED`). | `JournalValidator.assert_balanced()` using `Decimal` before flush. | Unit + PG16 integration: unbalanced insert MUST fail commit; single-leg insert MUST fail commit. |
| **I-2** | **No negative or invalid quantities** *(short/liability positions deferred in Task 3.2).* | `CHECK (allows_short = false)` on `financial_instruments`; `CHECK (quantity >= 0)` on `transaction_entries` & `position_snapshots`; `CHECK (quantity_scale BETWEEN 0 AND 12)`. | Oversell check under per-portfolio advisory lock before posting `SELL` / `TRANSFER_OUT`; fractional check against `allows_fractional`. | Reject selling 11 shares when holding 10; reject 1.5 shares of whole-share NSE stock; accept 0.00012345 BTC; reject setting `allows_short = true`. |
| **I-3** | **Transaction corrections never destroy original history.** | `BEFORE UPDATE OR DELETE` immutability triggers on `transactions`, `transaction_entries`, `transaction_fees`, `dividend_records`; `UNIQUE(reverses_txn_id)`; bi-directional `CHECK` locking `txn_type='REVERSAL' ⇔ is_reversal=true ⇔ reverses_txn_id IS NOT NULL ⇔ notes`. | No `update`/`delete` repository methods exist on ledger models; `post_reversal()` blocks reversing a `REVERSAL` and inherits original `trade_date`, `settlement_date`, and `settlement_status`. | PG16 integration: raw SQL `UPDATE`/`DELETE` raises exception; mismatched `is_reversal`/`txn_type` raises `CheckViolation`; double-reversal raises `IntegrityError`; reversal-of-reversal rejected. |
| **I-4** | **No duplicate source transaction or file is applied twice.** | `UNIQUE(user_id, file_sha256)` on `external_imports`; `UNIQUE(portfolio_id, dedup_hash)` on `transactions`; `UNIQUE(instrument_id, action_type, ex_date, external_event_key)` on `corporate_actions`; partial unique `uq_ca_app_one_active` on `corporate_action_applications`. | Idempotent import pipeline with deterministic occurrence-index matching across overlapping files + cross-source `DUPLICATE_SUSPECTED` queue. | Re-uploading same CSV/CAS fails dedup; overlapping CSV with `E` committed / `F` file rows classifies `1..E` as `DUPLICATE_EXACT` and `>E` as `DUPLICATE_SUSPECTED`. |
| **I-5** | **All financial amounts have an explicit ISO-4217 / currency code.** | `NOT NULL` + `CHECK (char_length(currency) = 3 AND currency = upper(currency))` (up to 10 chars for FX crypto ticker pairs) on every monetary table. | `Money` value object forbids arithmetic on mismatched currencies without explicit `ExchangeRate`. | Unit tests: `Money("100","INR") + Money("1","USD")` raises `CurrencyMismatchError`; `float` inputs raise `TypeError`. |
| **I-6** | **Cost basis reconciles exactly to transaction history.** | Foreign keys + immutable entries; rebuildable projection tables (`position_snapshots`, `cash_balances`). | Deterministic replay verifier: rebuild from `transactions` == persisted `position_snapshots` to `Decimal("0.000001")`; full exit sweeps cost basis to `0.000000`. | Golden-master & property-based tests: wipe projections → replay → bit-for-bit identical cost basis & cash balances. |
| **I-7** | **Realized and unrealized P&L are calculated and stored separately.** | Separate columns (`realized_pnl_cum_base` vs `unrealized_pnl_base`) & separate entry account (`REALIZED_GAIN_LOSS`). | Separate calculation methods; dividends/interest tracked separately in `INCOME_DIVIDEND`/`INCOME_INTEREST`. | Golden-master partial-sell test verifies realized gain on sold qty and untouched unrealized gain on remaining qty. |
| **I-8** | **External cash movements are strictly distinguished from investment returns.** | `is_external_cash_flow BOOLEAN NOT NULL` on `transactions`; `EXTERNAL_CAPITAL` entry account type. | `TWR` / `XIRR` engines read ONLY `is_external_cash_flow = true` rows (end-of-day netted per date) as capital flows; `DEPOSIT`/`WITHDRAWAL` never hit P&L. | Test: deposit ₹1,00,000 into zero-return cash portfolio → `unrealized_pnl = 0`, `realized_pnl = 0`, `TWR = 0%`, `XIRR = 0%`; multiple same-day flows net cleanly. |
| **I-9** | **Corporate actions preserve economic consistency.** | `CHECK (ratio > 0)`, `CHECK (cost_allocation_ratio BETWEEN 0 AND 1)`; global `corporate_actions` (`event_status`) linked to per-account `corporate_action_applications`. | Pre/post conservation check: `new_cost_base == old_cost_base` (net of explicit cash boot/cash-in-lieu); **live-state `preview_sha256` recomputed under advisory lock** at both approval and commit. | Tests for 5:1 split, 1:1 bonus, 70:30 demerger, merger, rights subscribe, and holding change (`100 → 150`) between preview and approval MUST return `409 STALE_CORPORATE_ACTION_PREVIEW`. |
| **I-10** | **Portfolio valuations explicitly identify stale or missing prices.** | `NOT NULL` `freshness_status` & `valuation_status`/`completeness_status` CHECK constraints; nullable `market_price_native` / `total_market_value`. | Valuation engine refuses to substitute `0` or purchase cost; emits structured `warnings_json`. | Test: missing price for 1 of 3 holdings → `completeness_status = 'INCOMPLETE'`, `total_market_value = NULL`, `xirr = NULL`, `valued_market_value` clearly populated. |
| **I-11** | **All user-owned records enforce strict ownership isolation.** | `portfolios UNIQUE(id, user_id)` → `accounts FK(portfolio_id, user_id)` + `UNIQUE(id, user_id, portfolio_id)` → composite FKs on `transactions`, `corporate_action_applications`, `dividend_records`, `cash_balances`, `position_snapshots`, `portfolio_valuations`, `external_imports`, `import_records`, `reconciliation_records`, plus ownership trigger for `broker_connection_id`. | Every API query filters by `auth.user_id` via `get_auth_context`; cross-user access returns `404` (no existence leak). | PG16 integration tests attempting raw SQL cross-user / cross-portfolio / cross-account inserts on **every** user-owned table (all MUST fail with `ForeignKeyViolation` or trigger exception). |
| **I-12** | **Every accounting change is auditable.** | Append-only hash-chained `audit_events` (`trg_audit_events_append_only`) reused from Task 2. | Every write service calls `append_audit_event()` inside the same DB transaction (and commits failure audit events for rejected imports!). | Verify `verify_audit_chain().valid == True` after create, import, post, reverse, adjust, corporate action, reconcile. |
| **I-13** | **No binary floating-point in financial calculations.** | Zero `FLOAT`/`REAL`/`DOUBLE PRECISION` columns verified by schema introspection test! | AST/lint check or runtime `isinstance(x, float)` guard in `Money`/`Quantity`/`ExchangeRate`. | Automated schema test inspects `information_schema.columns` for accounting tables asserting zero float columns. |
| **I-14** | **Read-only permission boundary intact.** | Existing `broker_connections CHECK (access_mode = 'read_only')` preserved. | `assert_read_only_operation()` applied to new routes/capabilities; zero order/transfer/SIP endpoints exist. | Route-table inspection test extending Task 2's forbidden-endpoint test across all new `/api/v1/*` routes. |
| **I-15** | **No financial data or PII leaks into logs.** | N/A (application layer). | Extended logging contract: emit only IDs, counts, status codes — zero amounts, quantities, prices, raw CSV rows, PAN, BOID, or folio numbers. | Test captures structured JSON log output across import + posting + error paths and asserts absence of seeded PAN, BOID, folio, rupee amounts, and CSV substrings. |
| **I-16** | **Fee records and journal entries strictly reconcile (aggregate, type, currency, gas & reversal).** | Composite FK `transaction_fees(journal_entry_id, transaction_id)`; `UNIQUE(reverses_fee_id)`; `transaction_entries.capitalized_fee_amount` / `capitalized_fee_base_amount`; deferred trigger `trg_txn_fees_reconcile` validating (1) entry type mapping, (2) currency/base-currency + `round_half_even_6()`, (3) **aggregate** `SUM(fee)` grouped by `journal_entry_id`, (4) exact capitalized-fee allocation, (5) header rollups, (6) crypto gas disposal leg, and (7) exact reversal fee mirror (`orig_fee.transaction_id = parent.reverses_txn_id`, identical fields/instrument qty, count match). | Ledger service derives header rollups from `transaction_fees`; handles crypto third-asset gas disposal legs and reversal fee mirroring (`reverses_fee_id`). | Raw SQL PG16 tests: orphan fee fails FK; wrong entry type fails commit; two ₹40 fees vs `capitalized_fee_amount = ₹100` (or `₹50`) fails commit; unitemized `EXPENSE_FEE` fails commit; wrong `reverses_fee_id` txn or mismatched `fee_instrument_qty` fails commit; reversal cancels net fees to `0`. |
| **I-17** | **Trade-date vs settlement-date & unconfirmed cash buckets remain consistent.** | `transactions.settlement_status IN ('CONFIRMED','INFERRED_CALENDAR','UNCONFIRMED')` with bi-directional null check (`UNCONFIRMED ⇔ settlement_date IS NULL`); `cash_balances` checks `unsettled_balance = unsettled_receivable - unsettled_payable`, `unconfirmed_balance = unconfirmed_receivable - unconfirmed_payable`, `trade_date_balance = settled_balance + unsettled_balance + unconfirmed_balance`, `available_balance = settled_balance - unsettled_payable - unconfirmed_payable`. | Settlement resolver priority: (1) statement date (`CONFIRMED`), (2) verified exchange holiday calendar (`INFERRED_CALENDAR`), (3) unknown (`UNCONFIRMED` + `NULL` date — **never** weekend-only guess or `COALESCE(settlement_date, trade_date)`!). `REVERSAL` inherits original `trade_date`, `settlement_date`, and `settlement_status`. | T+1 NSE holiday-shift test (trade day before exchange holiday shifts settlement past holiday); missing-calendar test sets `UNCONFIRMED` + `settlement_date IS NULL` and excludes proceeds from `settled_balance` & `available_balance`; reversal inherits status & clears exact bucket. |
| **I-18** | **Corporate-action applications are isolated per account.** | `corporate_action_applications` table with composite FK `(account_id, user_id, portfolio_id)` & partial unique `uq_ca_app_one_active`. | Fan-out processes each eligible account independently; skips `SKIPPED_DUPLICATE` per account without blocking other accounts; supports safe retry after `FAILED` and re-apply after `REVERSED`. | Multi-account split test: Account A (`SKIPPED_DUPLICATE`), Account B (`APPLIED`), Account C (`FAILED` then retried to `APPLIED`) — reversing Account B leaves A & C untouched. |

---

## 2. Testing Strategy for Task 3.2+ (100% Offline, Deterministic)

Matches Task 2's verified offline execution pattern (`pytest-socket`):
- **Unit tests:** `pytest -m unit --disable-socket --allow-unix-socket`
- **PG16 Integration tests:** `pytest -m integration --allow-hosts=127.0.0.1,::1`

### 2.1 Test Pyramid

1. **Value Object & Math Unit Tests**
   - `Money`, `Quantity`, `ExchangeRate`, `Ratio` reject `float`, `NaN`, `Infinity`, currency mismatches.
   - `ROUND_HALF_EVEN` vs `ROUND_HALF_UP` rounding tests; `prec=34` overflow/division stability; explicit residual booking tests.
   - XIRR solver edge cases: single cash flow, same-sign flows, SIP monthly stream, negative return (`-50%`), zero return, < 1 day holding period, non-convergent synthetic series → returns `NULL` safely.
   - TWR chain-linking: end-of-day convention, multiple same-day external cash flows netted, first-day inflow (`V_start = 0`), mid-period full withdrawal reset.
   - FX return decomposition identity: `U_asset_base + U_fx_base == U_base`.

2. **Golden-Master Fixtures (Hand-Verified Spreadsheet Math)**
   - Scenario A: Indian equity T+1 (buy 2 lots + partial sell across an NSE trading holiday + dividend with TDS + brokerage/STT/stamp duty/GST/DP + trade-date vs settled vs unconfirmed cash checks).
   - Scenario B: Indian MF SIP (12 monthly installments, 0.005% stamp duty deducted before units, IDCW reinvest, partial redemption with exit load, `SWITCH_OUT`+`SWITCH_IN`).
   - Scenario C: Corporate actions (5:1 split across 3 accounts with mixed duplicate/applied/failed states, 1:1 bonus with stale-preview rejection test, 70:30 demerger, cash-in-lieu fractional handling).
   - Scenario D: US equity in `USD` converted to `INR` (two FX rates, US 25% withholding tax, asset vs FX P&L split).
   - Scenario E: Crypto (BTC 8 dp fractional, ETH gas fee paid in ETH booking disposal cost basis & realized gain/loss, `USDT → BTC` swap without assuming `USDT = USD`).
   - Scenario F: Missing/stale prices and FX rates (`INCOMPLETE` vs `ESTIMATED` vs `COMPLETE`).

3. **Property-Based Tests (`hypothesis` — optional dev dependency in Task 3.2)**
   - Random sequences of valid `DEPOSIT`, `BUY`, `SELL`, `DIVIDEND`, `SPLIT`, `BONUS`, `REVERSAL` operations ALWAYS satisfy:
     - `SUM(DEBIT) == SUM(CREDIT)` for every txn.
     - `quantity >= 0` for all instruments.
     - `trade_date_balance == settled_balance + unsettled_balance + unconfirmed_balance`.
     - `rebuild_from_scratch() == incremental_projection()`.
     - Reversing a transaction restores cash (trade-date, settled, unsettled, unconfirmed), quantity, net fees, and cost basis exactly.

4. **PostgreSQL 16 Integration & Concurrency Tests**
   - Full Alembic migration upgrade (`0001` → `0002` → downgrade `0001` → upgrade `0002`).
   - Deferred triggers block unbalanced `transaction_entries` AND aggregate/classification/reversal fee mismatches at `COMMIT` (including raw SQL two-fee ₹40+₹40 vs ₹100 test!).
   - Immutability triggers block `UPDATE`/`DELETE` on `transactions`, `transaction_entries`, `transaction_fees`, `dividend_records`.
   - Bi-directional `REVERSAL` & `settlement_status` CHECK constraints verified via raw SQL.
   - **Full composite ownership FK suite** verifies cross-user/cross-portfolio/cross-account inserts fail in PG16 on `accounts`, `transactions`, `corporate_action_applications`, `dividend_records`, `cash_balances`, `position_snapshots`, `portfolio_valuations`, `external_imports`, `import_records`, `reconciliation_records`, and `broker_connection_id` trigger!
   - Concurrent `POST` requests with identical `dedup_hash` → exactly **1** succeeds, others rejected cleanly via advisory lock + unique constraint.
   - Concurrent `POST` sells competing for last 10 shares → serialized by per-portfolio advisory lock; **zero** oversell possible!
   - Concurrent duplicate file upload (`file_sha256`) → exactly **1** `external_imports` row created.
   - Overlapping CSV occurrence-index test (`E` committed, `F` incoming identical fills without `external_ref_id`).
   - Partial unique `uq_ca_app_one_active` concurrency test + stale `preview_sha256` rejection (100 → 150 shares between preview & approve, AND between approve & commit) + safe retry after `FAILED` + re-apply after `REVERSED`.
   - Audit chain verification passes end-to-end across all operations (including rejected import failure audit persistence!).
   - Schema introspection asserts zero `float`/`double precision`/`real` columns in accounting schema.

5. **Security & Isolation Regression Tests**
   - All Task 2/2.1/2.2 tests stay green (zero auth/cookie/rate-limit regressions).
   - Cross-user `404` isolation tests across portfolios, accounts, transactions, CA applications, imports, valuations, reconciliation records.
   - Malicious file upload tests (oversized file, path-traversal filename `../../etc/passwd`, fake PDF MIME, Excel formula payload).
   - Log-redaction test verifying zero PAN, BOID, folio, password, rupee amount, or raw CSV text in logs.
   - Forbidden-operation scan across every registered FastAPI route in OpenAPI schema.
