# RIAAN Wealth — Accounting Invariants & Test Strategy

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Rule:** Every invariant below has **defense-in-depth enforcement** (PostgreSQL constraint/trigger + domain service check + automated offline tests).

---

## 1. Mandatory Financial Invariants (12 Core + 3 Operational)

| # | Invariant | PostgreSQL Enforcement | Service / Domain Enforcement | Verification Test |
|---|---|---|---|---|
| **I-1** | **Debits and credits balance for every journal transaction** (`SUM(DR) = SUM(CR)` per currency AND in `base_currency`, ≥ 2 legs). | Deferred constraint trigger on `transaction_entries` (`DEFERRABLE INITIALLY DEFERRED`). | `JournalValidator.assert_balanced()` using `Decimal` before flush. | Unit + PG16 integration: unbalanced insert MUST fail commit; single-leg insert MUST fail commit. |
| **I-2** | **No negative or invalid quantities** unless instrument explicitly supports short/liability (`allows_short = true`). | `CHECK (quantity >= 0)` on `transaction_entries` & `position_snapshots`; `CHECK (quantity_scale BETWEEN 0 AND 12)`. | Oversell check under per-portfolio advisory lock before posting `SELL` / `TRANSFER_OUT`; fractional check against `allows_fractional`. | Reject selling 11 shares when holding 10; reject 1.5 shares of whole-share NSE stock; accept 0.00012345 BTC. |
| **I-3** | **Transaction corrections never destroy original history.** | `BEFORE UPDATE OR DELETE` immutability triggers on `transactions`, `transaction_entries`, `transaction_fees`, `dividend_records`; `UNIQUE(reverses_txn_id)`. | No `update`/`delete` repository methods exist on ledger models; only `post_reversal()` + replacement txn. | PG16 integration: raw SQL `UPDATE`/`DELETE` on committed txn raises exception; double-reversal raises `IntegrityError`. |
| **I-4** | **No duplicate source transaction or file is applied twice.** | `UNIQUE(user_id, file_sha256)` on `external_imports`; `UNIQUE(portfolio_id, dedup_hash)` on `transactions`; `UNIQUE(instrument_id, action_type, ex_date, external_event_key)` on `corporate_actions`. | Idempotent import pipeline + cross-source fuzzy duplicate queue (`DUPLICATE_SUSPECTED`). | Re-uploading same CSV/CAS fails dedup; re-posting same transaction returns/raises `DuplicateTransactionError`; legitimate dual same-day split fills survive via `occurrence_index`. |
| **I-5** | **All financial amounts have an explicit ISO-4217 / currency code.** | `NOT NULL` + `CHECK (char_length(currency) = 3 AND currency = upper(currency))` (up to 10 chars for FX crypto ticker pairs) on every monetary table. | `Money` value object forbids arithmetic on mismatched currencies without explicit `ExchangeRate`. | Unit tests: `Money("100","INR") + Money("1","USD")` raises `CurrencyMismatchError`; `float` inputs raise `TypeError`. |
| **I-6** | **Cost basis reconciles exactly to transaction history.** | Foreign keys + immutable entries; rebuildable projection tables (`position_snapshots`, `cash_balances`). | Deterministic replay verifier: rebuild from `transactions` == persisted `position_snapshots` to `Decimal("0.000001")`. | Golden-master & property-based tests: wipe projections → replay → bit-for-bit identical cost basis & cash balances. |
| **I-7** | **Realized and unrealized P&L are calculated and stored separately.** | Separate columns (`realized_pnl_cum_base` vs `unrealized_pnl_base`) & separate entry account (`REALIZED_GAIN_LOSS`). | Separate calculation methods; dividends/interest tracked separately in `INCOME_DIVIDEND`/`INCOME_INTEREST`. | Golden-master partial-sell test verifies realized gain on sold qty and untouched unrealized gain on remaining qty. |
| **I-8** | **External cash movements are strictly distinguished from investment returns.** | `is_external_cash_flow BOOLEAN NOT NULL` on `transactions`; `EXTERNAL_CAPITAL` entry account type. | `TWR` / `XIRR` engines read ONLY `is_external_cash_flow = true` rows as capital flows; `DEPOSIT`/`WITHDRAWAL` never hit P&L. | Test: deposit ₹1,00,000 into zero-return cash portfolio → `unrealized_pnl = 0`, `realized_pnl = 0`, `TWR = 0%`, `XIRR = 0%`! |
| **I-9** | **Corporate actions preserve economic consistency.** | `CHECK (ratio > 0)`, `CHECK (cost_allocation_ratio BETWEEN 0 AND 1)`; `corporate_action_id` FK linkage. | Pre/post conservation check: `new_cost_base == old_cost_base` (net of explicit cash boot/cash-in-lieu). | Tests for 5:1 split, 1:1 bonus (fresh tax-lot date, nil bonus tax cost, preserved total cost), 70:30 demerger, merger, rights subscribe. |
| **I-10** | **Portfolio valuations explicitly identify stale or missing prices.** | `NOT NULL` `freshness_status` & `valuation_status`/`completeness_status` CHECK constraints; nullable `market_price_native` / `total_market_value`. | Valuation engine refuses to substitute `0` or purchase cost; emits structured `warnings_json`. | Test: missing price for 1 of 3 holdings → `completeness_status = 'INCOMPLETE'`, `total_market_value = NULL`, `xirr = NULL`, `valued_market_value` clearly populated. |
| **I-11** | **All user-owned records enforce strict ownership isolation.** | `user_id NOT NULL` FK on every user-owned table + composite FK `(account_id, user_id, portfolio_id)` on `transactions`. | Every API query filters by `auth.user_id` via `get_auth_context`; cross-user access returns `404` (no existence leak). | Integration test with User A & User B: User B cannot read/import/reconcile/reverse User A's portfolio; raw SQL cross-user account FK insert fails. |
| **I-12** | **Every accounting change is auditable.** | Append-only hash-chained `audit_events` (`trg_audit_events_append_only`) reused from Task 2. | Every write service calls `append_audit_event()` inside the same DB transaction (and commits failure audit events for rejected imports!). | Verify `verify_audit_chain().valid == True` after create, import, post, reverse, adjust, corporate action, reconcile. |
| **I-13** | **No binary floating-point in financial calculations.** | Zero `FLOAT`/`REAL`/`DOUBLE PRECISION` columns verified by schema introspection test! | AST/lint check or runtime `isinstance(x, float)` guard in `Money`/`Quantity`/`ExchangeRate`. | Automated schema test inspects `information_schema.columns` for accounting tables asserting zero float columns. |
| **I-14** | **Read-only permission boundary intact.** | Existing `broker_connections CHECK (access_mode = 'read_only')` preserved. | `assert_read_only_operation()` applied to new routes/capabilities; zero order/transfer/SIP endpoints exist. | Route-table inspection test extending Task 2's forbidden-endpoint test across all new `/api/v1/*` routes. |
| **I-15** | **No financial data or PII leaks into logs.** | N/A (application layer). | Extended logging contract: emit only IDs, counts, status codes — zero amounts, quantities, prices, raw CSV rows, PAN, BOID, or folio numbers. | Test captures structured JSON log output across import + posting + error paths and asserts absence of seeded PAN, BOID, folio, rupee amounts, and CSV substrings. |

---

## 2. Testing Strategy for Task 3.2+ (100% Offline, Deterministic)

Matches Task 2's verified offline execution pattern (`pytest-socket`):
- **Unit tests:** `pytest -m unit --disable-socket --allow-unix-socket`
- **PG16 Integration tests:** `pytest -m integration --allow-hosts=127.0.0.1,::1`

### 2.1 Test Pyramid

1. **Value Object & Math Unit Tests**
   - `Money`, `Quantity`, `ExchangeRate`, `Ratio` reject `float`, `NaN`, `Infinity`, currency mismatches.
   - `ROUND_HALF_EVEN` vs `ROUND_HALF_UP` rounding tests; `prec=34` overflow/division stability.
   - XIRR solver edge cases: single cash flow, same-sign flows, SIP monthly stream, negative return (`-50%`), zero return, < 1 day holding period, non-convergent synthetic series → returns `NULL` safely.
   - TWR chain-linking across deposits/withdrawals and zero-balance gaps.
   - FX return decomposition identity: `U_asset_base + U_fx_base == U_base`.

2. **Golden-Master Fixtures (Hand-Verified Spreadsheet Math)**
   - Scenario A: Indian equity (buy 2 lots + partial sell + dividend with TDS + brokerage/STT/stamp duty/GST/DP).
   - Scenario B: Indian MF SIP (12 monthly installments, 0.005% stamp duty deducted before units, IDCW reinvest, partial redemption with exit load, `SWITCH_OUT`+`SWITCH_IN`).
   - Scenario C: Corporate actions (5:1 split, 1:1 bonus with fresh tax-lot date, 70:30 demerger, cash-in-lieu fractional handling).
   - Scenario D: US equity in `USD` converted to `INR` (two FX rates, US 25% withholding tax, asset vs FX P&L split).
   - Scenario E: Crypto (BTC 8 dp fractional, ETH gas fee paid in ETH, `USDT → BTC` swap without assuming `USDT = USD`).
   - Scenario F: Missing/stale prices and FX rates (`INCOMPLETE` vs `ESTIMATED` vs `COMPLETE`).

3. **Property-Based Tests (`hypothesis` — optional dev dependency in Task 3.2)**
   - Random sequences of valid `DEPOSIT`, `BUY`, `SELL`, `DIVIDEND`, `SPLIT`, `BONUS`, `REVERSAL` operations ALWAYS satisfy:
     - `SUM(DEBIT) == SUM(CREDIT)` for every txn.
     - `quantity >= 0` for all non-short instruments.
     - `rebuild_from_scratch() == incremental_projection()`.
     - Reversing a transaction restores cash, quantity, and cost basis exactly.

4. **PostgreSQL 16 Integration & Concurrency Tests**
   - Full Alembic migration upgrade (`0001` → `0002` → downgrade `0001` → upgrade `0002`).
   - Deferred trigger blocks unbalanced `transaction_entries` at `COMMIT`.
   - Immutability triggers block `UPDATE`/`DELETE` on `transactions`, `transaction_entries`, `transaction_fees`, `dividend_records`.
   - Composite FK blocks cross-user/cross-portfolio `transactions`.
   - Concurrent `POST` requests with identical `dedup_hash` → exactly **1** succeeds, others rejected cleanly via advisory lock + unique constraint.
   - Concurrent `POST` sells competing for last 10 shares → serialized by per-portfolio advisory lock; **zero** oversell possible!
   - Concurrent duplicate file upload (`file_sha256`) → exactly **1** `external_imports` row created.
   - Audit chain verification passes end-to-end across all operations (including rejected import failure audit persistence!).
   - Schema introspection asserts zero `float`/`double precision`/`real` columns in accounting schema.

5. **Security & Isolation Regression Tests**
   - All Task 2/2.1/2.2 tests stay green (zero auth/cookie/rate-limit regressions).
   - Cross-user `404` isolation tests across portfolios, accounts, transactions, imports, valuations, reconciliation records.
   - Malicious file upload tests (oversized file, path-traversal filename `../../etc/passwd`, fake PDF MIME, Excel formula payload).
   - Log-redaction test verifying zero PAN, BOID, folio, password, rupee amount, or raw CSV text in logs.
   - Forbidden-operation scan across every registered FastAPI route in OpenAPI schema.
