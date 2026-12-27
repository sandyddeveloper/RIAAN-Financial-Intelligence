# RIAAN Wealth — Transaction Taxonomy & Double-Entry Mapping

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Rule:** Every transaction posts ≥ 2 balanced `transaction_entries` legs where `SUM(DEBIT) = SUM(CREDIT)` per currency.

---

## 1. Canonical Transaction Types (16 Types)

Indian mutual fund and broker-specific action labels are normalized into **16 canonical `txn_type` values** plus an optional `txn_subtype` column for domain fidelity (e.g., `SIP`, `SWITCH_OUT`, `SWITCH_IN`, `IDCW_PAYOUT`, `IDCW_REINVEST`, `REDEMPTION`, `DRIP`).

| # | `txn_type` | External Cash Flow? | Typical `txn_subtype` | Effect on Cash | Effect on Asset Qty | Effect on Cost Basis | Effect on Realized P&L | Effect on Unrealized P&L |
|---|---|---|---|---|---|---|---|---|
| 1 | `BUY` | **No** *(internal swap)* | `market_buy`, `sip`, `lump_sum`, `switch_in`, `rights_subscribe`, `crypto_swap_in` | Decreases (`-gross - uncapitalized_fees - taxes`) | Increases (`+qty`) | Increases (`+net_cost`) | None (`0`) | Updates as market price diverges from new cost |
| 2 | `SELL` | **No** *(internal swap)* | `market_sell`, `redemption`, `switch_out`, `buyback`, `crypto_swap_out`, `cash_in_lieu` | Increases (`+gross - fees - taxes`) | Decreases (`-qty`) | Decreases by cost of disposed units | **Recognizes** (`proceeds - disposed_cost - selling_costs*`) | Remaining position updates |
| 3 | `DEPOSIT` | **Yes (`+CF`)** | `bank_in`, `salary_contrib`, `broker_payin` | Increases (`+amount`) | None (`0`) | None (`0`) | None (`0`) | None (`0`) |
| 4 | `WITHDRAWAL` | **Yes (`-CF`)** | `bank_out`, `broker_payout` | Decreases (`-amount`) | None (`0`) | None (`0`) | None (`0`) | None (`0`) |
| 5 | `DIVIDEND` | **No** *(investment return)* | `cash_dividend`, `interim`, `final`, `special`, `idcw_payout` | Increases (`+gross - withholding_tax`) | None (`0`) | None (`0`) | Recognizes dividend income *(distinct from capital gain)* | None *(market price drops post ex-date)* |
| 6 | `INTEREST` | **No** *(investment return)* | `savings_interest`, `bond_coupon`, `liquid_interest`, `staking_reward` | Increases (`+gross - tds`) | None *(or `+qty` if paid in kind via linked `REINVESTMENT`)* | None | Recognizes interest income | None |
| 7 | `FEES` | **No** *(expense)* | `dp_annual_charge`, `amc_charge`, `platform_fee`, `custody_fee` | Decreases (`-amount`) | None (`0`) | None *(unless explicitly capitalized per rule)* | Reduces net return (`expense`) | None |
| 8 | `TAX` | **No** *(tax drag)* | `tds`, `foreign_withholding`, `stt_standalone`, `advance_tax_note` | Decreases (`-amount`) | None (`0`) | None | Reduces after-tax return (`expense`) | None |
| 9 | `SPLIT` | **No** | `forward_split`, `reverse_split` | None (`0`) *(cash-in-lieu handled as linked `SELL`/`DIVIDEND`)* | Multiplies by `num/den` | **Total unchanged**; per-unit cost scaled by `den/num` | None (`0`) | Total unchanged (price adjusts inversely) |
| 10 | `BONUS` | **No** | `bonus_shares`, `bonus_units` | None (`0`) | Increases by bonus units | **Total unchanged** (bonus lot cost = `0` for tax!) | None (`0`) | Per-unit average diluted; total value consistent |
| 11 | `MERGER` | **No** | `merger_in`, `merger_out`, `demerger_spin_off`, `isin_migration` | None *(optional boot/cash-in-lieu separate leg)* | Old qty → `0` (or reduced), new qty created | Allocated by legal ratio (total preserved across legs) | None (unless cash boot triggers disposal per tax rule) | Recomputed on new instrument price |
| 12 | `REINVESTMENT` | **No** *(internal return)* | `drip`, `idcw_reinvest`, `liquid_etf_div_reinvest` | None net *(paired with `DIVIDEND` crediting cash, then debited into asset)* | Increases (`+new_units`) | Increases by net reinvested amount (fresh lot date!) | Income recognized on paired `DIVIDEND` | New lot tracks from reinvestment NAV/price |
| 13 | `TRANSFER_IN` | **Depends** *(Yes if external portfolio; No if intra-portfolio account move)* | `internal_transfer`, `external_demat_in`, `gift_received`, `wallet_in` | Increases if cash transfer | Increases (`+qty`) | **Preserves original carry-over cost basis** (for internal) or stated transfer basis | None (`0`) | Updates against market price |
| 14 | `TRANSFER_OUT` | **Depends** *(Yes if external; No if intra-portfolio)* | `internal_transfer`, `external_demat_out`, `wallet_out` | Decreases if cash transfer | Decreases (`-qty`) | Removes carry-over cost basis | None (`0`) | Updates remaining position |
| 15 | `ADJUSTMENT` | **No** *(must NOT distort TWR without explicit review)* | `rounding_0_001`, `opening_balance`, `reconciliation_fix` | Adjusts only if explicitly fixing cash drift | Adjusts ±delta | Adjusts explicitly with mandatory `notes` | Flagged separately from organic gain/loss | Recomputes |
| 16 | `REVERSAL` | Mirrors negated original txn | `reversal_of_posted` | Exact opposite sign of original | Exact opposite sign of original | Exact opposite sign of original | Cancels original recognized gain/loss | Reverts snapshot |

*\*Selling costs deductibility depends on asset class/jurisdiction (e.g., Indian equity STT vs brokerage; crypto/VDA `Sec 115BBH` restriction — see [`COST_BASIS_AND_PNL.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/COST_BASIS_AND_PNL.md)).*

---

## 2. Double-Entry Journal Templates

Every template below satisfies `SUM(DEBIT) = SUM(CREDIT)` in both transaction currency and portfolio base currency.

### 2.1 `BUY` (e.g., Indian Equity or MF Purchase with Stamp Duty)
- **Example:** Buy ₹10,000 MF units; stamp duty ₹0.50 deducted from investment → ₹9,999.50 allotted in units.
  - `DEBIT` `ASSET_POSITION` (`MF scheme`, `qty = units`) = `9999.50`
  - `DEBIT` `EXPENSE_FEE` (`STAMP_DUTY`) = `0.50` *(or capitalized into `ASSET_POSITION` if jurisdiction/policy capitalizes)*
  - `CREDIT` `CASH` (`INR`) = `10000.00`
- **Multi-Currency Example (US Equity in USD, base INR):**
  - Each leg stores native `USD` amount + `fx_rate_to_base` (trade-date rate) + `INR` `base_amount`. Any sub-paisa rounding residual (≤ ₹0.01) posts explicitly to `FX_GAIN_LOSS` so `base_amount` balances to the exact paisa.

### 2.2 `SELL` (Realized Gain Example)
- **Example:** Sell stock costing ₹8,000 for ₹10,000 gross; brokerage/STT/GST = ₹25.
  - `DEBIT` `CASH` (`INR`) = `9975.00`
  - `DEBIT` `EXPENSE_FEE` (`fees + taxes`) = `25.00`
  - `CREDIT` `ASSET_POSITION` (`stock`, `qty = sold_qty`, at carrying cost) = `8000.00`
  - `CREDIT` `REALIZED_GAIN_LOSS` = `2000.00`
- *(Loss example: `DEBIT` `REALIZED_GAIN_LOSS` for the loss amount instead.)*

### 2.3 `DEPOSIT` / `WITHDRAWAL` (External Cash Flows)
- **`DEPOSIT` (`is_external_cash_flow = true`):**
  - `DEBIT` `CASH` = `amount`
  - `CREDIT` `EXTERNAL_CAPITAL` = `amount`
- **`WITHDRAWAL` (`is_external_cash_flow = true`):**
  - `DEBIT` `EXTERNAL_CAPITAL` = `amount`
  - `CREDIT` `CASH` = `amount`

### 2.4 `DIVIDEND` (with Withholding Tax / TDS)
- **Example:** Gross dividend ₹1,000, TDS ₹100, net cash ₹900.
  - `DEBIT` `CASH` = `900.00`
  - `DEBIT` `EXPENSE_TAX` (`TDS` / `FOREIGN_WITHHOLDING_TAX`) = `100.00`
  - `CREDIT` `INCOME_DIVIDEND` = `1000.00`

### 2.5 `REINVESTMENT` (MF IDCW Reinvest / US DRIP)
Modeled as **two correlated transactions** (sharing `correlation_id`) so income and cost basis stay crystal clear:
1. `DIVIDEND` (`txn_subtype = 'idcw_reinvest'`): credits `INCOME_DIVIDEND` (`gross`), debits `EXPENSE_TAX` (`TDS`), debits `CASH` (`net`).
2. `REINVESTMENT` (`txn_subtype = 'idcw_reinvest'`): debits `ASSET_POSITION` (`+new_units`, `cost = net`), credits `CASH` (`net`).
- *Benefit:* User sees accurate dividend yield AND accurate new-lot cost basis for future capital gains!

### 2.6 Indian Mutual Fund `SWITCH` (`SWITCH_OUT` + `SWITCH_IN`)
Modeled as **two correlated transactions** sharing `correlation_id` (because under Indian tax law a switch is a **redemption + fresh purchase**, triggering taxable capital gains on `SWITCH_OUT`!):
1. `SELL` (`txn_subtype = 'switch_out'`): disposes old scheme units → proceeds to `CASH` (or `COST_BASIS_CLEARING`).
2. `BUY` (`txn_subtype = 'switch_in'`): uses proceeds from `CASH`/`COST_BASIS_CLEARING` → acquires new scheme units (net of stamp duty).

### 2.7 `SPLIT` & `BONUS`
- Value-neutral journal entries using `CORPORATE_ACTION_CLEARING` (debit `ASSET_POSITION` new qty, credit `ASSET_POSITION` old qty, monetary `amount = 0.00` — or full cost-basis reclassification from old lot to new qty so `total cost basis` is strictly unchanged).
- Detailed examples in [`CORPORATE_ACTIONS_DESIGN.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/CORPORATE_ACTIONS_DESIGN.md).

### 2.8 `TRANSFER_IN` / `TRANSFER_OUT`
- **Intra-portfolio move** (e.g., transferring shares between *Account A* and *Account B* within the same portfolio): two correlated legs sharing `correlation_id`, `is_external_cash_flow = false`, routed via `COST_BASIS_CLEARING` so **zero P&L is realized** and **cost basis is preserved**.
- **External move** (e.g., bringing an existing external holding into RIAAN for the first time): `TRANSFER_IN` with `is_external_cash_flow = true` (at market value for TWR entry point, while storing original acquisition cost for P&L/tax metadata — see note in §3).

### 2.9 `REVERSAL`
- Exact negated mirror of every `transaction_entries` row (`DEBIT` ↔ `CREDIT`) of `reverses_txn_id`.
- **Bi-directional consistency invariant (DB `CHECK` + service):**
  - `txn_type = 'REVERSAL'` ⇔ `is_reversal = true` ⇔ `reverses_txn_id IS NOT NULL` ⇔ `notes` non-empty.
  - A transaction can be reversed **at most once** (`UNIQUE(reverses_txn_id)`).
  - **No reversal of a reversal:** service layer rejects reversing a row whose `txn_type = 'REVERSAL'` (to restore an erroneously reversed transaction, post a fresh replacement transaction sharing `correlation_id`).
- **Date preservation for settlement & positions:** A `REVERSAL` **inherits the original transaction's `trade_date` and `settlement_date`** so reversing an unsettled T+1 trade cancels its `unsettled_payable` / `unsettled_receivable` cleanly without creating phantom settled-cash dips (its own UTC execution timestamp is stored in `created_at`).
- **Fee mirroring:** Every `transaction_fees` row of the original transaction is copied onto the reversal with **positive** `amount`/`base_amount` (preserving `amount >= 0`), `reverses_fee_id = <orig_fee_id>`, and `journal_entry_id` pointing to the flipped reversal leg! Fee reports **MUST** negate fee rows whose parent transaction has `is_reversal = true` (or sum directly from `transaction_entries` `EXPENSE_FEE`/`EXPENSE_TAX`).
- **Correction workflow:** To fix an erroneous committed `BUY`, post (1) `REVERSAL` of wrong `BUY` + (2) new corrected `BUY` sharing a `correlation_id`. Original row remains permanently intact.

### 2.10 Mandatory Fee-to-Journal Consistency Rules
1. **No Orphan Fees:** Every `transaction_fees` row MUST reference a valid `journal_entry_id` belonging to the **same `transaction_id`** via composite FK `(journal_entry_id, transaction_id) -> transaction_entries(id, transaction_id)`. Multiple itemized charges (e.g., STT + GST + SEBI) may share one grouped `EXPENSE_FEE`/`EXPENSE_TAX` entry OR map 1:1 — either way, their exact sums MUST reconcile!
2. **Exact Sum Reconciliation (Per Currency & Base Currency):**
   - `SUM(transaction_fees.amount WHERE NOT is_tax AND NOT capitalized_in_cost)` == `SUM(transaction_entries.amount WHERE entry_account_type = 'EXPENSE_FEE')` (per `(transaction_id, currency)` AND in `base_currency`).
   - `SUM(transaction_fees.amount WHERE is_tax AND NOT capitalized_in_cost)` == `SUM(transaction_entries.amount WHERE entry_account_type = 'EXPENSE_TAX')`.
   - `SUM(transaction_fees.amount WHERE capitalized_in_cost = true)` == the exact fee slice embedded in the `ASSET_POSITION` debit (for `BUY`) — **never double-counted** in `EXPENSE_FEE` or `EXPENSE_TAX`!
3. **Derived Header Rollups (Never Hand-Entered Independently):**
   - `transactions.total_fees_base = SUM(transaction_fees.base_amount WHERE NOT is_tax)`
   - `transactions.total_taxes_base = SUM(transaction_fees.base_amount WHERE is_tax)`
   - `transactions.total_fees` / `total_taxes` = exact same sums in `transactions.currency` (when all fees share `transactions.currency`) or converted strictly via `base_amount / transactions.fx_rate_to_base` (`ROUND_HALF_EVEN` to `6 dp`).
4. **Crypto Third-Asset Gas Fees (Example: `0.002 ETH` Gas Paid on `USDT → UNI` Swap):**
   - `transaction_fees` records `fee_instrument_id = ETH`, `fee_instrument_qty = 0.002`, `amount` = fair-value fiat equivalent at tx timestamp, `currency`, `base_amount`, `journal_entry_id` → expense/asset leg.
   - Because spending `ETH` as gas is a **disposal of ETH**, the journal MUST include:
     - `CREDIT ASSET_POSITION` (`ETH`, `qty = 0.002`) at carrying cost basis of `0.002 ETH` (e.g., `₹400.00`)
     - `DEBIT EXPENSE_FEE` *(or `ASSET_POSITION` of `UNI` if `capitalized_in_cost = true`)* at fair value of `0.002 ETH` (e.g., `₹500.00`)
     - `CREDIT REALIZED_GAIN_LOSS` = `₹100.00` *(or `DEBIT` if loss)*
   - Result: `ETH` quantity drops by `0.002`, `ETH` cost basis drops by `₹400.00`, fee/capitalized cost is exactly `₹500.00`, and realized gain is `₹100.00` — debits and credits balance to `₹500.00`! *(Exact Indian VDA `Sec 115BBH` / 2025 Act tax treatment of gas fee disposal & deductibility requires CA confirmation.)*
5. **Reversal Symmetry:** Reversing any transaction (including the crypto-gas swap above) flips every leg and mirrors every `transaction_fees` row via `reverses_fee_id`, driving net cash, net quantity, net cost basis, net realized P&L, and net fees/taxes back to `0.000000`.

---

## 3. External Cash Flows vs Investment Returns

Mixing capital additions with investment gains is the #1 accounting bug in personal portfolio trackers. RIAAN strictly separates:

| Category | Transaction Types | Included in Net Invested? | Included in TWR / XIRR Investment Return? |
|---|---|---|---|
| **External Cash Flow (`is_external_cash_flow = true`)** | `DEPOSIT`, `WITHDRAWAL`, *external* `TRANSFER_IN` / `TRANSFER_OUT` | **Yes** (`+` deposit, `-` withdrawal) | **Cash flow boundary / input ONLY** — never counted as profit! |
| **Internal Portfolio Swap (`false`)** | `BUY`, `SELL`, `REINVESTMENT`, intra-portfolio `TRANSFER_IN`/`TRANSFER_OUT`, `SPLIT`, `BONUS`, `MERGER` | **No** (moves value between cash & assets inside portfolio) | Only price movement, realized gain/loss, and income affect return |
| **Investment Income & Drag (`false`)** | `DIVIDEND`, `INTEREST`, `FEES`, `TAX` | **No** | **Yes** (income adds to return; fees/taxes subtract from return) |
| **Corrections (`false`)** | `REVERSAL`, `ADJUSTMENT` | Cancels original effect | `ADJUSTMENT` is flagged in `portfolio_valuations.warnings_json` so users spot non-organic adjustments immediately |

> **Opening Balance Rule:** When a user first imports an existing portfolio (e.g., via CAMS CAS history), historical `BUY`/`SIP` transactions should be imported with their true dates. If older history is unavailable and only an opening position is entered, record it as `TRANSFER_IN` (`txn_subtype = 'opening_balance'`) with `is_external_cash_flow = true` using the known opening market value as the TWR starting point, and document the missing prior history clearly in performance metadata.
