# RIAAN Wealth — Corporate Actions Design

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Scope:** Representation, deterministic processing design, idempotency, traceability, and edge cases. **No processing code implemented in Task 3.1.**

---

## 1. Core Principles

1. **Zero Silent In-Place Rewrites:** Historical `BUY` transactions are **never** mutated to reflect splits, bonuses, or mergers. Every corporate action lives in `corporate_actions` and generates linked, immutable ledger `transactions` referencing `corporate_action_id`.
2. **Economic Conservation:** Total carrying cost basis is preserved across splits, bonuses, mergers, and demergers (except where cash-in-lieu or taxable boot explicitly exits the position).
3. **Date Discipline:** Always distinguish `announcement_date`, `ex_date`, `record_date`, `allotment_date`, and `pay_date`. Holding-period and eligibility rules depend on different dates!
4. **Idempotency:** `UNIQUE(instrument_id, action_type, ex_date, external_event_key)` plus `dedup_hash` on generated `transactions` guarantee re-running the corporate-action processor never double-applies an event.
5. **Reversibility:** If an exchange filing or manual entry was incorrect, reverse all generated transactions via `REVERSAL` entries (sharing `correlation_id`), mark the `corporate_actions` row `reversed`, and replay projections deterministically.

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
  1. `book_cash` *(default when issuer pays cash)*: floor allotted shares to `quantity_scale`; wait for/record cash-in-lieu payout as a linked `SELL` (`txn_subtype = 'cash_in_lieu'`) so cost basis of the fractional entitlement exits cleanly.
  2. `flag_manual_review`: if fractional quantity occurs without cash amount yet, emit a `reconciliation_records` entry (`DISCREPANCY_OPEN`) instead of silently rounding away shares!

### 3.2 Double-Counting Prevention With Broker / CAS Imports
- **Classic Bug:** Broker CSV or CAMS CAS statement *already* contains a `BONUS` or `DIVIDEND` row, **and** a market-data corporate action feed also detects the same `BONUS`/`DIVIDEND`.
- **Mitigation:**
  - Before auto-applying any `corporate_actions` row of type `BONUS`, `SPLIT`, `DIVIDEND`, `RIGHTS_ISSUE`, or `MERGER` to an account, check if a matching `transactions` row (same `account_id`, `instrument_id`, `txn_type`, date within `±3` business days, matching ratio/amount tolerance) already exists from `groww_csv` / `cas_*`.
  - If matched → link `metadata_json.matched_external_txn_id` and mark account-level application as skipped (never double-apply!).
  - If ambiguous → require **explicit user preview & approval** before posting corporate-action transactions.

### 3.3 Eligibility Across Multiple Accounts
- Eligibility is evaluated **per `(portfolio_id, account_id, instrument_id)`** using settled/trade holdings strictly **prior to `ex_date`** (excluding purchases on or after `ex_date`).
- A user holding `HDFCBANK` in two separate demat accounts receives separate attributable `transactions` per account (so each account reconciles independently against its own broker statement / CDSL CAS).

### 3.4 Historical Price Adjustment Consistency
- `price_history` keeps **raw unadjusted prices** (`is_adjusted = false`) for portfolio valuation on historical dates (because ledger quantities are unadjusted on dates *prior* to `ex_date`!).
- Never multiply pre-split ledger quantity by pre-split raw price or post-split quantity by post-split unadjusted-mismatch price.
- Optional adjusted series (`is_adjusted = true`) is reserved solely for charts & Task 7 backtesting.

### 3.5 Reproducibility Workflow (Task 3.2+ Preview → Apply)
1. **Stage:** Record `corporate_actions` row with `status = 'pending'`.
2. **Dry-Run Preview:** Compute eligible accounts, old/new quantities, old/new cost basis, fractional residuals, and potential duplicates with imported statements — return preview DTO without mutating ledger.
3. **Commit:** Within a single `Depends(get_db_session, scope="function")` transaction under the per-portfolio advisory lock:
   - Insert balanced `transactions` + `transaction_entries` referencing `corporate_action_id`.
   - Update `corporate_actions.status = 'applied'`.
   - Rebuild affected `position_snapshots` and `portfolio_valuations`.
   - Append `audit_events` entry (`event_type = 'corporate_action.applied'`, `actor_type = 'user'` or `'system'`).
4. **Conservation Assertion:** Assert `abs(sum_new_cost_base - sum_old_cost_base - cash_boot_delta) == 0` (to ledger scale `0.000001`).

---

## 4. Assumptions Flagged for Human / CA Verification
- Indian demerger `cost_allocation_ratio` must come from the issuer's official Section `47(vid)` / Income-tax Act 2025 disclosure notice — never estimated from day-1 open prices silently.
- Cash-in-lieu taxation on mergers/reverse splits and bonus stripping rules (`Sec 94(8)` / 2025 Act equivalent) require CA confirmation.
