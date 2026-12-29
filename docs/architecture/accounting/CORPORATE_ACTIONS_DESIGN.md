# RIAAN Wealth — Corporate Actions Design

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Scope:** Representation, deterministic processing design, idempotency, traceability, and edge cases. **No processing code implemented in Task 3.1.**

---

## 1. Core Principles

1. **Zero Silent In-Place Rewrites:** Historical `BUY` transactions are **never** mutated to reflect splits, bonuses, or mergers. Every global issuer event lives in `corporate_actions` (`event_status`), while each affected `(account, portfolio)` tracks its own execution lifecycle in **`corporate_action_applications`** and links generated immutable `transactions` via `corporate_action_application_id`.
2. **Economic Conservation:** Total carrying cost basis is preserved across splits, bonuses, mergers, and demergers (except where cash-in-lieu or taxable boot explicitly exits the position).
3. **Date Discipline:** Always distinguish `announcement_date`, `ex_date`, `record_date`, `allotment_date`, and `pay_date`. Holding-period and eligibility rules depend on different dates!
4. **Two-Layer Idempotency:**
   - **Global event:** `UNIQUE(instrument_id, action_type, ex_date, external_event_key)` on `corporate_actions`.
   - **Per-account application:** Partial unique index `uq_ca_app_one_active ON corporate_action_applications(corporate_action_id, account_id) WHERE application_status NOT IN ('REVERSED', 'FAILED')` + `UNIQUE(idempotency_key)` + `dedup_hash` on generated `transactions`. This guarantees re-running the processor never double-applies an event, while still allowing safe retries after `FAILED` or controlled re-application after `REVERSED`.
5. **Reversibility & Partial-Failure Isolation:** If an event affects 3 accounts (e.g., Groww Demat, Account B, Portfolio 2), each account succeeds, skips (duplicate), fails, or reverses **independently** inside `corporate_action_applications`. Reversing Account A's application posts `REVERSAL` transactions for Account A's generated `transactions` (sharing `reversal_correlation_id`), marks Account A's row `REVERSED`, and leaves Account B untouched.

---

## 2. Supported Corporate Action Types (8 Types)

| # | Action Type | Inputs Stored in `corporate_actions` | Generated Ledger Event(s) | Quantity Impact | Total Cost Basis Impact | Holding-Period Impact *(Future `tax_lots`)* |
|---|---|---|---|---|---|---|
| 1 | **Stock Split / Reverse Split** | `ratio_numerator`, `ratio_denominator`, `ex_date`, `record_date`, `cash_in_lieu_policy` | `SPLIT` (reclassifies old qty → new qty via `CORPORATE_ACTION_CLEARING`) | `new_qty = old_qty × (num / den)` *(fractional handled per §3)* | **Unchanged**; unit cost × `(den / num)` | **Inherits original `BUY` date** |
| 2 | **Bonus Issue** | `ratio_numerator`, `ratio_denominator`, `ex_date`, `record_date`, `allotment_date` | `BONUS` (adds bonus shares/units) | `bonus_qty = old_qty × (num / den)` | **Total unchanged**; performance avg diluted; **tax lot cost = `₹0`** for bonus shares! | **Bonus lot starts fresh on `allotment_date`** *(original shares keep original date)* |
| 3 | **Cash Dividend / MF IDCW Payout** | `cash_per_unit`, `currency`, `ex_date`, `record_date`, `pay_date` | `DIVIDEND` + `dividend_records` row (TDS separated into `transaction_fees`) | Unchanged | Unchanged | Unchanged |
| 4 | **Dividend Reinvestment (DRIP / IDCW Reinvest)** | `cash_per_unit`, `reinvested_nav`/price, `pay_date` | Paired `DIVIDEND` + `REINVESTMENT` (shared `correlation_id`) + `dividend_records` row | `+reinvested_units` | Increases by net reinvested cash | **New lot starts fresh on reinvestment date** |
| 5 | **Merger / Amalgamation** | `instrument_id` (old), `target_instrument_id` (new), `ratio_numerator`, `ratio_denominator`, optional `cash_per_unit` (boot) | Paired `MERGER` (`merger_out` old + `merger_in` new, shared `correlation_id`); optional cash leg | Old qty → `0`; new qty = `old_qty × ratio` | Old total cost carries over to new instrument (adjusted for cash boot if applicable — CA review) | Typically carries over in qualifying Indian amalgamations *(flag for CA confirmation!)* |
| 6 | **Demerger / Spin-Off** | `instrument_id` (parent), `target_instrument_id` (resulting), `ratio_numerator`, `ratio_denominator`, `cost_allocation_ratio` (`0..1`) | Paired `MERGER` (`demerger_spin_off`): reduces parent cost basis by `cost_allocation_ratio`, allocates exact slice to new resulting shares | Parent qty unchanged (unless share reduction); resulting qty = `parent_qty × ratio` | `parent_new_cost = old × (1 - r)`, `resulting_cost = old × r` (`sum = old` exactly!) | Typically carries over original parent acquisition date *(flag for CA confirmation!)* |
| 7 | **Rights Issue** | `ratio_numerator`, `ratio_denominator`, `issue_price_per_unit`, `ex_date`, `pay_date` | Subscribed: `BUY` (`txn_subtype='rights_subscribe'`) at `issue_price_per_unit`. Renounced/Lapsed: separate `SELL` of rights entitlement (if traded) or no ledger entry (if lapsed). | `+subscribed_qty` (only if user exercised!) | Increases by `subscribed_qty × issue_price + fees` | Fresh acquisition date for subscribed shares *(verify allotment date for CA review)* |
| 8 | **Symbol / ISIN Change** | `instrument_id`, `target_instrument_id` (NULL for ticker-only rename), `ex_date`, new identifier value | **Ticker-only rename:** update `instrument_identifiers` (`effective_to` old, insert new) — **zero ledger transactions needed!** **ISIN migration:** optional `MERGER` (`isin_migration`) if exchange/RTA treats as new instrument key. | Unchanged | Unchanged | Unchanged |

---

## 3. Critical Edge Cases

### 3.1 Fractional Shares & Cash-in-Lieu
- Indian equities (`allows_fractional = false`, `quantity_scale = 0`) cannot receive `1.5` shares from a `3:2` bonus, `1:3` demerger, or reverse split.
- Policy (`corporate_actions.cash_in_lieu_policy`):
  1. `book_cash` *(default when issuer pays cash)*: floor allotted shares to `quantity_scale`; store `fractional_qty_residual` and `cash_in_lieu_expected` on `corporate_action_applications`; wait for/record cash-in-lieu payout as a linked `SELL` (`txn_subtype = 'cash_in_lieu'`) so cost basis of the fractional entitlement exits cleanly.
  2. `flag_manual_review`: if fractional quantity occurs without cash amount yet, emit a `reconciliation_records` entry (`DISCREPANCY_OPEN`) instead of silently rounding away shares!

### 3.2 Double-Counting Prevention With Broker / CAS Imports
- **Classic Bug:** Broker CSV or CAMS CAS statement *already* contains a `BONUS` or `DIVIDEND` row, **and** a market-data corporate action feed also detects the same `BONUS`/`DIVIDEND`.
- **Per-Account Mitigation (`corporate_action_applications`):**
  - Before applying a global `corporate_actions` event to an account, check if a matching `transactions` row (same `account_id`, `user_id`, `portfolio_id`, `instrument_id`, `txn_type`, date within `±3` business days, matching ratio/amount tolerance) already exists from `groww_csv` / `cas_*`.
  - Exact match → set `duplicate_check_status = 'MATCHED_EXTERNAL_TXN'`, `matched_external_txn_id = <txn_uuid>`, and `application_status = 'SKIPPED_DUPLICATE'` (never double-apply!).
  - Ambiguous match → set `duplicate_check_status = 'AMBIGUOUS_REVIEW'`, keep `application_status = 'PREVIEWED'`, and require explicit user approval before posting.
  - Because tracking is **per account**, Groww Demat may be `SKIPPED_DUPLICATE` (already in Groww CSV) while Account B is `APPLIED` (not yet imported).

### 3.3 Eligibility & Ownership Isolation Across Multiple Accounts
- Eligibility is evaluated **per `(user_id, portfolio_id, account_id, instrument_id)`** using holdings strictly **prior to `ex_date`** (excluding purchases on or after `ex_date`).
- Composite FK `(account_id, user_id, portfolio_id) -> accounts(id, user_id, portfolio_id)` on `corporate_action_applications` guarantees a corporate action application can never cross user or portfolio boundaries.
- Zero-holding accounts evaluated during batch fan-out are recorded as `SKIPPED_INELIGIBLE` (auditable proof they were checked) or omitted if never held before `ex_date`.

### 3.4 Historical Price Adjustment Consistency
- `price_history` keeps **raw unadjusted prices** (`is_adjusted = false`) for portfolio valuation on historical dates (because ledger quantities are unadjusted on dates *prior* to `ex_date`!).
- Never multiply pre-split ledger quantity by pre-split raw price or post-split quantity by post-split unadjusted-mismatch price.
- Optional adjusted series (`is_adjusted = true`) is reserved solely for charts & Task 7 backtesting.

### 3.5 Per-Account State Machine & Reproducibility Workflow (Task 3.2+)
```
PENDING → PREVIEWED → APPROVED → APPLIED
   │          │           │         └──→ REVERSED (links reversal_correlation_id + reversal_txn_id)
   │          │           └──→ FAILED (increment attempt_count, store redacted last_error_summary; safe retry!)
   │          ├──→ SKIPPED_DUPLICATE (links matched_external_txn_id)
   │          └──→ SKIPPED_INELIGIBLE (eligible_quantity = 0)
```

#### Canonical `preview_sha256` Input Payload (Tamper & Drift Proof)
`preview_sha256` is the SHA-256 of canonical sorted-key JSON binding **both** the proposed result **and** the exact underlying state it was derived from:
- `schema_version` (`1`)
- Global event identity & version: `corporate_action_id`, `corporate_action_event_version`, `corporate_action_updated_at`, `event_status`, and all economic parameters (`action_type`, `ex_date`, `record_date`, `allotment_date`, `ratio_numerator`, `ratio_denominator`, `cost_allocation_ratio`, `cash_per_unit`, `issue_price_per_unit`, `currency`, `target_instrument_id`, `cash_in_lieu_policy`)
- Ownership scope: `user_id`, `portfolio_id`, `account_id`
- Live ledger snapshot strictly prior to `ex_date`: `eligible_quantity`, `eligible_cost_basis_base`, `affecting_txn_count`, `last_affecting_txn_id`, `last_affecting_sequence_no`
- Active accounting rules: `quantity_scale`, `allows_fractional`, `cost_basis_method`
- Duplicate-detection state: `duplicate_check_status`, `matched_external_txn_id`
- Computed outputs: `calculated_new_qty`, `fractional_qty_residual`, `cash_in_lieu_expected`

#### Deterministic Locking Order (Prevents Event-Edit TOCTOU & Deadlocks)
Every preview, approval, and commit operation MUST acquire locks in this **strict global order** and hold **both locks until `COMMIT`**:
1. **Lock global event first:** `SELECT ... FROM corporate_actions WHERE id = :ca_id FOR SHARE`  
   *(Prevents any concurrent `UPDATE` / parameter edit on `corporate_actions` until this transaction finishes, while allowing multiple accounts/portfolios to process the same event concurrently.)*
2. **Lock portfolio second:** `SELECT pg_advisory_xact_lock(hashtextextended('riaan:portfolio:' || portfolio_id::text, 0))`  
   *(Serializes all ledger mutations inside the target portfolio.)*
- **Event-edit contract:** Updating a global `corporate_actions` row acquires `SELECT ... FOR UPDATE` on that row (automatically blocking against active `FOR SHARE` locks), increments `event_version = event_version + 1` and updates `updated_at`, and **MUST NEVER** acquire a portfolio advisory lock (eliminates AB/BA deadlocks!).
- **Applied-event immutability rule:** If any `corporate_action_applications` row for that event already has `application_status = 'APPLIED'`, editing its economic parameters is forbidden — mark the old event `event_status = 'superseded'`, create a corrected global event, and reverse/reapply affected accounts explicitly.

#### Workflow Steps
1. **Register Global Event:** Insert `corporate_actions` row with `event_status = 'announced'` or `'verified'`, `event_version = 1` *(never conflated with per-account posting!)*.
2. **Dry-Run Preview (Per Account):** Acquire `corporate_actions FOR SHARE` → portfolio advisory lock, compute canonical preview payload above **after** both locks are held, persist `preview_snapshot_json` + `preview_sha256` + `corporate_action_event_version` + `corporate_action_updated_at`, and set `application_status = 'PREVIEWED'`. Zero ledger mutation!
3. **Approve (State-Drift & Event-Version Checked Under Both Locks):**
   - Acquire `corporate_actions FOR SHARE` → portfolio advisory lock (held through `COMMIT`).
   - **Recalculate** eligibility, relevant holdings, corporate-action `event_version`/parameters, accounting rules, and duplicate check from **current committed state** *only after both locks are acquired*.
   - Compute `live_preview_sha256` from the freshly derived canonical JSON.
   - Verify **three-way match:** `submitted_preview_sha256 == stored_preview_sha256 == live_preview_sha256`.
   - On **any mismatch** (e.g., holdings changed `100 → 150`, or global bonus ratio changed from `1:1 → 2:1` / `event_version` incremented) → **reject with `409 Conflict` (`STALE_CORPORATE_ACTION_PREVIEW`)**, log redacted `audit_events` entry, do **not** mutate ledger, and require a fresh preview!
   - On match → set `application_status = 'APPROVED'`, `approved_by_user_id`, `approved_at`.
4. **Commit (Atomic Per Account, Re-Verified Under Both Locks):** Within `Depends(get_db_session, scope="function")`:
   - Acquire `corporate_actions FOR SHARE` → portfolio advisory lock (held through `COMMIT`).
   - Repeat live-state hash recomputation (`live_preview_sha256 == approved.preview_sha256`) if Commit runs in a separate transaction after Approve — zero TOCTOU window on either holdings **or** global event parameters!
   - Insert balanced `transactions` + `transaction_entries` referencing `corporate_action_id` AND `corporate_action_application_id` (composite ownership FK!).
   - Verify conservation assertion: `abs(sum_new_cost_base - sum_old_cost_base - cash_boot_delta) == 0` (to `0.000001`).
   - Update `corporate_action_applications.application_status = 'APPLIED'`, `applied_at = utc_now()`.
   - Rebuild affected `position_snapshots` and `portfolio_valuations`.
   - Append `audit_events` entry (`event_type = 'corporate_action.applied'`, `resource_type = 'corporate_action_application'`, `resource_id = app.id`).
5. **Failure Handling:** If a single account fails validation/posting, commit `application_status = 'FAILED'`, `attempt_count += 1`, and redacted `last_error_summary` + `audit_events` entry so other accounts are unaffected and retry is safe and traceable.

---

## 4. Assumptions Flagged for Human / CA Verification
- Indian demerger `cost_allocation_ratio` must come from the issuer's official Section `47(vid)` / Income-tax Act 2025 disclosure notice — never estimated from day-1 open prices silently.
- Cash-in-lieu taxation on mergers/reverse splits and bonus stripping rules (`Sec 94(8)` / 2025 Act equivalent) require CA confirmation.

### Historical Valuation Policy on Reversals

- Reversals inherit the original transaction's `trade_date`, so refreshing an existing `portfolio_valuations` snapshot on or after that `trade_date` restates economic history (cash, cost basis, realized P&L, dividends, fees, and taxes) to the corrected ledger state rather than preserving an uncorrected as-of-date snapshot.
