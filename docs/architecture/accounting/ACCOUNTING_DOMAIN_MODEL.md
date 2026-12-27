# RIAAN Wealth — Accounting Domain Model

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Scope:** Bounded contexts, aggregates, entities, value objects, and asset-class accounting rules for all 7 supported asset classes.

---

## 1. Bounded Contexts

To keep the modular monolith clean without microservices, the accounting engine is organized into five cohesive internal bounded contexts:

1. **Identity & Portfolio Container (`portfolios`, `accounts`)** — Scopes every balance and transaction to an authenticated `user_id` (strict isolation), logical portfolio (e.g., *Long-Term Core*, *Retirement*, *Crypto*), and custody/cash account (e.g., *Groww Demat*, *CAMS Direct Folio*, *US Brokerage*, *CoinDCX Spot*).
2. **Instrument Reference (`asset_categories`, `financial_instruments`, `instrument_identifiers`)** — Canonical, exchange- and provider-agnostic identity for every tradable or cash instrument, supporting ISIN, AMFI scheme code, NSE/BSE ticker, CUSIP/FIGI, and crypto chain/ticker aliases.
3. **Immutable Ledger (`transactions`, `transaction_entries`, `transaction_fees`, `corporate_actions`, `dividend_records`)** — Append-only double-entry record of economic events with full provenance, reversal links, and idempotency keys.
4. **Valuation & Projection (`cash_balances`, `position_snapshots`, `price_history`, `currency_exchange_rates`, `portfolio_valuations`, future `tax_lots`)** — Deterministic read projections, market price/NAV/FX lookups, freshness metadata, and performance metrics.
5. **Ingestion & Reconciliation (`external_imports`, `import_records`, `reconciliation_records`)** — Untrusted external inputs staged, validated, deduplicated, and reconciled against the internal ledger.

---

## 2. Value Objects (Immutable, Strictly Typed)

All value objects will be implemented in Python (`@dataclass(frozen=True)`) in Task 3.2+:

| Value Object | Fields | Validation / Invariants |
|---|---|---|
| `Money` | `amount: Decimal`, `currency: str` (ISO-4217 uppercase 3-char) | Rejects `float`, `NaN`, `Infinity`; rejects currency mismatch on `+`/`-` unless explicitly converted via `ExchangeRate`. |
| `Quantity` | `units: Decimal`, `precision_scale: int` | Rejects `float`, `NaN`, `Infinity`; checks `units >= 0` unless instrument explicitly allows short/liability positions (default `False`). |
| `ExchangeRate` | `base_currency: str`, `quote_currency: str`, `rate: Decimal`, `as_of_date: date`, `provider_id: UUID` | `rate > 0`; directional convention explicitly documented: `1 unit of base_currency = rate units of quote_currency`. |
| `PriceQuote` | `instrument_id: UUID`, `price: Decimal`, `currency: str`, `price_type: PriceType`, `price_timestamp: datetime`, `provider_id: UUID`, `freshness: FreshnessStatus` | `price >= 0`; never fabricated; carries explicit `is_adjusted` flag. |
| `Ratio` | `numerator: Decimal`, `denominator: Decimal` | `numerator > 0` and `denominator > 0`; used for splits, bonus issues, mergers, demergers without pre-rounding floating fractions. |
| `SourceProvenance` | `source_type: SourceType`, `import_id: UUID | None`, `import_record_id: UUID | None`, `broker_connection_id: UUID | None`, `external_ref_id: str | None`, `dedup_hash: str` | Required on every `transactions` row for auditability and idempotency. |
| `DataFreshness` | `status: FRESH | DELAYED | STALE | MISSING`, `age_seconds: int`, `threshold_seconds: int`, `market_session_note: str | None` | Attached to every valuation and position snapshot. |

---

## 3. Core Aggregates & Lifecycle States

### 3.1 `Portfolio` Aggregate
- **Root:** `Portfolio` (`user_id`, `name`, `base_currency`, `is_default`, `status`)
- **Contains:** `Account` records (cash, demat, mutual fund folio, brokerage, crypto wallet, bank/sweep).
- **Invariant:** A `Portfolio` belongs to exactly one `User`; all `Account` and `Transaction` rows belonging to it must match the same `user_id` and `portfolio_id`.

### 3.2 `FinancialInstrument` Aggregate
- **Root:** `FinancialInstrument` (`category_id`, `canonical_symbol`, `name`, `currency`, `exchange_code`, `allows_fractional`, `quantity_scale`, `is_active`)
- **Child Identifiers:** `InstrumentIdentifier` (`id_type`, `id_value`, `effective_from`, `effective_to`, `is_primary`).
- **Why Separate Identifiers:** Indian stocks change ticker symbols (e.g., `ZOMATO` → `ETERNAL`), undergo ISIN changes after splits/mergers, and mutual funds have *both* an AMFI numeric code (`120503`), ISIN growth (`INF...`), and RTA-specific scheme codes. Separating `instrument_identifiers` with effective dates prevents breaking historical lookups or creating duplicate instruments.

### 3.3 `Transaction` Aggregate
- **Root:** `Transaction` (header: type, dates, status, provenance, currency, FX rate, reversal links)
- **Children:**
  - `TransactionEntry[]` (minimum 2 legs; balanced debits and credits per currency)
  - `TransactionFee[]` (itemized STT, brokerage, exchange fee, SEBI turnover fee, stamp duty, GST, DP charge, exit load, gas/network fee, TDS, LTCG/STCG tax withheld)
- **State Machine:**
  - `POSTED` (immutable — committed via ledger service)
  - `REVERSED` (derived display state or flag via `reversed_by_txn_id` — original row remains intact; see immutability rules in [`ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_INVARIANTS_AND_TEST_STRATEGY.md))
  - Note: Unvalidated/draft records stay in `import_records` — they **never** pollute `transactions`.

### 3.4 `ExternalImport` Aggregate
- **Root:** `ExternalImport` (`file_sha256`, `source_type`, `status`, encrypted vault path, summary counts)
- **Children:** `ImportRecord[]` (each parsed row with normalized JSON, validation errors, dedup status, and nullable `posted_txn_id`)
- **State Machine:** `UPLOADED` → `PARSED` → `VALIDATED` → `PREVIEWED` → `COMMITTED` | `PARTIALLY_FAILED` | `FAILED` | `CANCELLED`.

---

## 4. Asset-Class-Specific Accounting Rules (All 7 Asset Classes)

Do **not** treat all 7 asset classes identically. The engine configures per-category defaults in `asset_categories` and per-instrument overrides in `financial_instruments`.

| # | Asset Class | Qty Semantics & Scale | Pricing / Valuation Source | Currency & FX | Dividend / Income Behavior | Key India / Domain Specifics |
|---|---|---|---|---|---|---|
| 1 | **Indian Equities** | Whole shares only (`allows_fractional = false`, `quantity_scale = 0`). | NSE/BSE EOD close (Bhavcopy primary, `yfinance` `.NS`/`.BO` fallback). | `INR` native (no FX conversion if base = `INR`). | Cash `DIVIDEND` (credited to cash account; TDS tracked separately). Corporate actions: split, bonus, rights, merger, demerger, buyback. | T+1 delivery settlement. Statutory charges itemized: brokerage, STT, exchange txn fee, SEBI fee, stamp duty, GST, DP charges. **No shorting** assumed for personal delivery holdings. |
| 2 | **Global Equities** | Fractional allowed (`allows_fractional = true`, `quantity_scale = 8`). | NYSE/NASDAQ/global exchange EOD or delayed quote (`yfinance` fallback). | Native (`USD`, `EUR`, `GBP`, etc.) → converted to portfolio base currency (`INR`) using trade-date FX for cost basis & valuation-date FX for market value. | Cash `DIVIDEND` in native currency; **foreign withholding tax** (e.g., US 25% under India-US DTAA) recorded explicitly as `TAX` fee/entry; optional `REINVESTMENT` (DRIP). | FX translation gain/loss separated from underlying stock return. LRS / Schedule FA reporting awareness (data captured cleanly, tax filing outside scope). |
| 3 | **Indian Mutual Funds** | Fractional units (`allows_fractional = true`, `quantity_scale = 4`; some RTAs emit 3 dp — preserve source precision up to 4 dp, tolerance `±0.001` flagged in reconciliation). | **Daily AMFI NAV** (end-of-day, published ~21:00–23:30 IST). Never intraday exchange price. | `INR` native (for domestic & INR-denominated feeder funds). | **Growth option:** no payout; returns accrue in NAV. **IDCW Payout:** `DIVIDEND` cash distribution (reduces NAV on ex-date; TDS tracked). **IDCW Reinvest:** `DIVIDEND` + `REINVESTMENT` new lot with fresh acquisition date & NAV. | **SIP** = scheduled `BUY` transaction linked by optional metadata (`sip_group_ref`). **Switch** = paired `SELL` (`SWITCH_OUT`) + `BUY` (`SWITCH_IN`) sharing a `correlation_id`. Stamp duty (`0.005%` on MF purchase since Jul 2020) reduces allocated units! Exit load applies on redemption and is itemized as `TRANSACTION_FEE`. |
| 4 | **International Mutual Funds** | Fractional units (`allows_fractional = true`, `quantity_scale = 6`). | Official fund NAV / Morningstar-style public feed / manual statement import (where automated feed is unavailable or restricted). | Native fund currency (`USD`, `EUR`, etc.) → FX conversion to base currency. | Income distribution (`DIVIDEND`) or automatic accumulation (`ACC` share class accrues in NAV). | Data reliability varies widely; **manual NAV import** must be supported as a first-class fallback, flagged with source provenance and staleness warning. Never substitute US ETF price for an unlisted offshore mutual fund. |
| 5 | **ETFs** (Indian & Global) | Indian ETFs: whole units (`quantity_scale = 0`, exchange-traded). Global ETFs: fractional allowed if broker supports (`quantity_scale = 8`). | **Exchange market price** (NSE/BSE/NYSE/NASDAQ), NOT iNAV or fund AMC NAV (optional reference `indicative_nav` metadata allowed, never silently substituted for market price). | Native exchange currency (`INR`, `USD`, etc.) + FX conversion when != base. | Cash `DIVIDEND` or `REINVESTMENT` (some Indian ETFs like LiquidBees issue fractional dividend units → handled as `DIVIDEND` + `REINVESTMENT` with configurable `allows_fractional = true` override!). | **Important Edge Case:** *LiquidBees / LiquidCase* daily dividend reinvestment requires `allows_fractional = true` override on that instrument despite category `ETF`. Treat exchange fees/STT per exchange rules. |
| 6 | **Cryptocurrency** | Highly fractional (`allows_fractional = true`, `quantity_scale = 12`; e.g., BTC 8 dp, ETH up to 12 dp inside ledger). | Exchange spot price (CCXT public endpoints, CoinGecko-style fallback) **24/7 UTC timestamped**. | Quote currency (`INR`, `USDT`, `USD`, `EUR`, etc.). **Stablecoin-to-fiat caveat:** `USDT` ≠ `USD` exactly — model `USDT` as its own crypto instrument with explicit FX/price lookup, never silently assume `1 USDT = 1 USD`! | Staking/airdrops (if tracked in future) mapped as `INTEREST` or `ADJUSTMENT` with explicit provenance note. | Crypto-to-crypto swaps (e.g., `BTC → ETH`) modeled as **two linked events**: `SELL BTC` for fiat-equivalent valuation + `BUY ETH` (or explicit `TRANSFER`/swap correlation) preserving disposal cost basis. Network/gas fees may be charged **in a third asset** (e.g., ETH gas for an ERC-20 transfer) → handled natively by `transaction_fees.fee_instrument_id` + `fee_instrument_qty` with explicit disposal journal leg. No trading/shorting; 24/7 staleness thresholds differ from equity markets. |
| 7 | **Cash & Cash Equivalents** | Currency units (`allows_fractional = true`, `quantity_scale = 6`). Includes broker cash, savings/sweep cash, unsettled cash, T-bills/money-market equivalents. | Par value `1.000000` in native currency (FX converted to base currency if foreign cash). | Explicit ISO-4217 currency code per `account` / `cash_balances` row (`INR`, `USD`, `EUR`, etc.). | Bank/broker interest recorded as `INTEREST` (with TDS fee if withheld). | Uninvested cash is tracked **separately from equity holdings** and separated by currency. **Deposits/Withdrawals** are external cash flows (excluded from TWR/XIRR investment return calculation). Cash deposits in a broker account MUST NOT be double-counted when imported from both bank/user entry and broker statement. |

---

## 5. Edge Cases Explicitly Addressed by the Domain Model

1. **Same Instrument Across Multiple Accounts / Folios:** A user may hold `INFY` in *Groww Demat* and another broker, or the same MF scheme across two folios. `position_snapshots` keys on `(portfolio_id, account_id, instrument_id)` — never collapsing folios silently — while portfolio-level views aggregate across accounts.
2. **MF Unit Precision Truncation (`±0.001`):** Different RTA statements emit 3 dp vs 4 dp units. Ledger retains up to `NUMERIC(28,12)`, and reconciliation surfaces tiny truncation drift explicitly (requiring user-approved `ADJUSTMENT` rather than silently overwriting history).
3. **Stamp Duty Deduction on Indian MF Purchases:** On Indian MF purchases, stamp duty (`0.005%` of gross investment) is deducted *before* units are allotted (`net_invested = gross - stamp_duty`, `units = net_invested / NAV`). Double-entry represents this cleanly: DR Asset (`net_invested`), DR Expense/Fee (`stamp_duty`), CR Cash (`gross`).
4. **Liquid ETFs Issuing Fractional Dividend Units:** Handled via instrument-level `allows_fractional = true` + `quantity_scale = 6` override over the `ETF` category default.
5. **Corporate Action Symbol/ISIN Rename:** `instrument_identifiers` stores time-bounded aliases (`effective_from`, `effective_to`), keeping one continuous `instrument_id` where economically continuous (ticker rename) or linking old/new `instrument_id` via `corporate_actions` when legally restructured (merger/demerger).
6. **Zero-Balance / Closed Positions:** When a holding's remaining quantity reaches exactly `0`, `position_snapshots` keeps the row (with `quantity = 0`, `remaining_cost_basis_base = 0`, `status = 'CLOSED'` or query filter `quantity > 0`) so realized P&L history and auditability remain intact without losing historical attribution.
7. **Crypto Gas Fees Denominated in Another Asset:** `transaction_fees` carries optional `fee_instrument_id` + `fee_instrument_qty` alongside `currency`, and the ledger books the third-asset disposal leg (carrying cost → fair value + realized gain/loss) — see [`TRANSACTION_TAXONOMY.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/TRANSACTION_TAXONOMY.md) §2.10.

---

## 6. Trade-Date vs Settlement-Date Accounting Rules

Indian equities/ETFs settle on **T+1** shifted by NSE/BSE trading holidays (while cash deposits and crypto settle `T+0`, and mutual-fund redemptions settle `T+1` to `T+3` depending on scheme). Skipping weekends alone is **NOT** sufficient — RIAAN enforces a strict three-tier priority:

### 6.1 Settlement-Date Resolution Priority (`settlement_status`)

| Priority | `settlement_status` | Rule | `settlement_date` Value |
|---|---|---|---|
| **1 (Highest)** | **`CONFIRMED`** | Explicit settlement date provided by broker contract note, tradebook, CAS statement, or inherently `T+0` events (`CASH` deposit/withdrawal, `CRYPTO` spot). | Exact confirmed `DATE` (`>= trade_date`). |
| **2** | **`INFERRED_CALENDAR`** | Computed as `trade_date + asset_categories.settlement_days` business days using a **verified exchange/market holiday calendar** covering the full interval `[trade_date, computed_date]`. | Calendar-verified `DATE` (`>= trade_date`). |
| **3 (Fallback)** | **`UNCONFIRMED`** | **Neither** a statement date **nor** a verified exchange holiday calendar covering the trade date exists. **NEVER guess with weekend-only math or `COALESCE(settlement_date, trade_date)`!** | **`NULL`** *(explicitly unknown — flagged in `reconciliation_records` / `warnings_json` until confirmed!)* |

### 6.2 Cash Projection Buckets (`cash_balances`)

| Concern | Accounting Basis | Deterministic Rule |
|---|---|---|
| **Position Ownership (`position_snapshots`)** | **`trade_date`** | Shares/ETF/MF units enter or exit holdings on `trade_date` (matches contract notes & Groww holdings view). *Note: MF allotment date caveat flagged for CA tax holding-period review in Task 7.* |
| **Settled Cash (`settled_balance`)** | `settlement_status IN ('CONFIRMED','INFERRED_CALENDAR') AND settlement_date <= as_of_date` | Sum of `CASH` entries confirmed/calendar-verified as settled on or before `as_of_date`. **Excludes `UNCONFIRMED` rows!** |
| **Unsettled Receivable (`unsettled_receivable`)** | `settlement_status IN ('CONFIRMED','INFERRED_CALENDAR') AND trade_date <= as_of_date < settlement_date` (net `DEBIT CASH`) | Known pending sale proceeds / dividends not yet settled/withdrawable. |
| **Unsettled Payable (`unsettled_payable`)** | `settlement_status IN ('CONFIRMED','INFERRED_CALENDAR') AND trade_date <= as_of_date < settlement_date` (net `CREDIT CASH`) | Known pending buy obligations / fees due at settlement. |
| **Unsettled Net (`unsettled_balance`)** | Derived | `unsettled_receivable - unsettled_payable`. |
| **Unconfirmed Receivable / Payable** | `settlement_status = 'UNCONFIRMED' AND trade_date <= as_of_date` | Cash legs whose settlement date is genuinely unknown (`unconfirmed_balance = unconfirmed_receivable - unconfirmed_payable`). |
| **Trade-Date Cash (`trade_date_balance`)** | **`trade_date <= as_of_date`** | **Exact identity:** `trade_date_balance == settled_balance + unsettled_balance + unconfirmed_balance`. |
| **Available Buying Cash (`available_balance`)** | Conservative cash | `settled_balance - unsettled_payable - unconfirmed_payable` *(excludes both unsettled and unconfirmed sale proceeds until settled, while reserving all pending/unconfirmed buy payables immediately)*. |
| **Reversals** | Inherited dates & status | `REVERSAL` **inherits the original transaction's `trade_date`, `settlement_date`, AND `settlement_status`** so reversing an unsettled or unconfirmed T+1 buy immediately cancels its exact bucket without distorting `settled_balance`. |
| **Out-of-Order Imports & Negative Cash Warnings** | Non-blocking warning *(approved decision)* | Negative cash does **not** block ledger import. Classification distinguishes: **(a) `NEGATIVE_SETTLED_UNSETTLED_TIMING`** (when `trade_date_balance >= 0` or covered by pending/unconfirmed receivable), vs **(b) `NEGATIVE_CASH_OUT_OF_ORDER`** (when negative balance persists after settlement, e.g., missing earlier `DEPOSIT` import → logged in `reconciliation_records`). |
| **Broker Reconciliation Matching** | Basis-matched | Compare broker *ledger / total cash* against `trade_date_balance`; compare broker *withdrawable / settled cash* against `settled_balance` / `available_balance`; surface `UNCONFIRMED` rows explicitly as `SETTLEMENT_DATE_UNCONFIRMED`. |

> **Why Date-Tagged `CASH` Entries + Explicit `settlement_status`?** Tagging `settlement_date` + `settlement_status` on `transactions` (rather than posting synthetic T+1 clearing journal rows) keeps the immutable ledger lean, guarantees deterministic rebuildability for any `as_of_date`, and ensures unknown settlement dates are **never** silently misrepresented as settled.

---

## 7. `CorporateActionApplication` Lifecycle Aggregate (Added in Rev 2)
Global issuer events (`corporate_actions`) are separated from per-account execution records (`corporate_action_applications`):
- **`corporate_actions`** represents the immutable/verified *market event* (`event_status`: `announced` | `verified` | `cancelled` | `superseded`).
- **`corporate_action_applications`** tracks each `(corporate_action_id, user_id, portfolio_id, account_id)` independently (`application_status`: `PENDING` | `PREVIEWED` | `APPROVED` | `APPLIED` | `SKIPPED_DUPLICATE` | `SKIPPED_INELIGIBLE` | `FAILED` | `REVERSED`), supporting safe retries, partial failures across multiple accounts, frozen preview hash approval, duplicate detection against imported CSV/CAS transactions, and per-account reversals.
