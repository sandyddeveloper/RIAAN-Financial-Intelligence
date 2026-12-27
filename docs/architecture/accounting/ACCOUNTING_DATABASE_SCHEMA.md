# RIAAN Wealth — Accounting Database Schema Blueprint

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Database Target:** PostgreSQL 16 + SQLAlchemy 2.x + Alembic (single-user local deployment)
> **Naming Conventions:** Inherits [`backend/app/db/base.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/db/base.py) (`ix_`, `uq_`, `ck_`, `fk_`, `pk_`) and `UtcTimestampMixin` (`created_at`, `updated_at` as `TIMESTAMPTZ` UTC).
> **Strict Rule:** **NO migrations or ORM models created in Task 3.1.** The 7 existing foundation tables are **100% unchanged**.

---

## 1. Compatibility With Existing 7 Foundation Tables

All existing tables from migration `0001_initial_foundation.py` are preserved untouched:

| Existing Table | Status | Referenced By (New Accounting FKs) |
|---|---|---|
| `users` | **Unchanged** | `portfolios`, `accounts`, `transactions`, `external_imports`, `reconciliation_records`, `position_snapshots`, `portfolio_valuations` |
| `user_settings` | **Unchanged** | Read-only lookup for `base_currency` (`VARCHAR(3)`) & `timezone` (`Asia/Kolkata`). Note: no FK added to `user_settings` so existing table stays untouched. |
| `auth_sessions` | **Unchanged** | None |
| `broker_connections` | **Unchanged** | `accounts.broker_connection_id`, `external_imports.broker_connection_id` |
| `data_providers` | **Unchanged** | `price_history.provider_id`, `currency_exchange_rates.provider_id`, `corporate_actions.provider_id`, `external_imports.provider_id` |
| `audit_events` | **Unchanged** | Referenced logically (`resource_type`, `resource_id`, `actor_type IN ('user','system','scheduler','security')`) via `append_audit_event()` |
| `system_config` | **Unchanged** | Optional accounting/valuation config keys (e.g., stale thresholds, tax-rule version pointers) |

### Task 1 → Task 3.1 Table Name Mapping

| Task 1 Draft Name (`RIAAN_DATABASE_BLUEPRINT.md`) | Task 3.1 Normalized Name | Notes |
|---|---|---|
| `audit_logs` | `audit_events` *(existing Task 2)* | Preserved untouched; no `'agent'` actor type. |
| `instruments` | `financial_instruments` + `asset_categories` | Normalized category rules & precision settings. |
| *(inline `symbol`, `isin`, `amfi_code`)* | `instrument_identifiers` | Supports time-bounded symbol/ISIN/AMFI/CUSIP changes. |
| `mutual_fund_schemes` | `financial_instruments.metadata_json` *(+ optional phase-2 extension `mutual_fund_scheme_details`)* | Keeps Task 3.2 lean; optional extension noted in §4. |
| `market_prices` + `historical_prices` + `nav_history` | `price_history` (+ partial index for latest) | Unified time-series schema with `price_type`, `is_adjusted`, `parquet_path` hook. |
| `fx_rates` | `currency_exchange_rates` | Explicit `base_currency`, `quote_currency`, `rate`, `rate_type`. |
| `cas_imports` | `external_imports` + `import_records` | Generalizes to Groww CSV/XLSX, CAS PDF, generic CSV/XLSX, future broker syncs. |
| `reconciliation_runs` | `reconciliation_records` | Row-level discrepancy tracking with resolution status. |
| `holdings` | `position_snapshots` | Rebuildable dated projection keyed by `(portfolio_id, account_id, instrument_id, as_of_date)`. |
| `portfolio_snapshots` | `portfolio_valuations` | Dated portfolio-level valuation with freshness/completeness & return metrics. |
| `transactions` (flat single-entry) | `transactions` + `transaction_entries` + `transaction_fees` + `cash_balances` | Upgraded to full immutable double-entry ledger. |
| `tax_lots` | Documented as **Phase 3.x Extension Table** (§3.19) | Cleanly plugs into `transactions` without rewriting ledger. |

---

## 2. Entity-Relationship Diagram

```mermaid
erDiagram
    users ||--o{ portfolios : owns
    users ||--o{ accounts : owns
    users ||--o{ external_imports : uploads
    portfolios ||--o{ accounts : groups
    broker_connections |o--o{ accounts : "read-only link"
    asset_categories ||--o{ financial_instruments : classifies
    financial_instruments ||--o{ instrument_identifiers : has_aliases
    financial_instruments ||--o{ price_history : priced_by
    data_providers ||--o{ price_history : supplies
    data_providers ||--o{ currency_exchange_rates : supplies
    data_providers |o--o{ corporate_actions : reports
    portfolios ||--o{ transactions : records
    accounts ||--o{ transactions : executes_in
    external_imports |o--o{ import_records : parses
    external_imports |o--o{ transactions : originates
    import_records |o--o| transactions : posts_as
    transactions ||--|{ transaction_entries : contains
    transactions ||--o{ transaction_fees : incurs
    transactions |o--o| transactions : reverses
    financial_instruments |o--o{ transaction_entries : moves
    financial_instruments |o--o{ dividend_records : distributes
    transactions |o--o| dividend_records : settles
    financial_instruments ||--o{ corporate_actions : undergoes
    corporate_actions |o--o{ transactions : generates
    accounts ||--o{ cash_balances : holds
    portfolios ||--o{ position_snapshots : snapshots
    accounts ||--o{ position_snapshots : breaks_down
    financial_instruments ||--o{ position_snapshots : tracks
    portfolios ||--o{ portfolio_valuations : values
    portfolios ||--o{ reconciliation_records : reconciles
    external_imports |o--o{ reconciliation_records : compares
```

---

## 3. Complete Table Specifications (18 Core Tables + 2 Deferred Extension Tables)

> **Global Conventions:**
> - **No `FLOAT`/`REAL`/`DOUBLE PRECISION` columns anywhere** for financial values.
> - All timestamps are `TIMESTAMPTZ` stored in UTC.
> - All currency codes are `VARCHAR(3)` uppercase ISO-4217 with `CHECK (char_length(col) = 3 AND col = upper(col))`.
> - **Soft-delete policy:** Financial ledger/audit/import history tables are **never deleted** (only reversed or marked inactive).

### 3.1 `portfolios`
- **Purpose:** Top-level logical container for a user's wealth (e.g., Core Long-Term, Retirement, Crypto).
- **Columns:**
  - `id` `UUID` PK (default `uuid4`)
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `name` `VARCHAR(100)` NOT NULL
  - `description` `TEXT` NULL
  - `base_currency` `VARCHAR(3)` NOT NULL DEFAULT `'INR'`
  - `cost_basis_method` `VARCHAR(24)` NOT NULL DEFAULT `'weighted_average'` (performance display default)
  - `tax_basis_method` `VARCHAR(24)` NOT NULL DEFAULT `'fifo'`
  - `is_default` `BOOLEAN` NOT NULL DEFAULT `false`
  - `is_active` `BOOLEAN` NOT NULL DEFAULT `true`
  - `created_at`, `updated_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(user_id, name)`; `CHECK (char_length(base_currency) = 3 AND base_currency = upper(base_currency))`; `CHECK (cost_basis_method IN ('fifo','weighted_average','specific_id'))`; `CHECK (tax_basis_method IN ('fifo','weighted_average','specific_id'))`.
- **Indexes:** Partial unique `uq_portfolios_one_default_per_user ON (user_id) WHERE is_default = true`; `ix_portfolios_user_active ON (user_id, is_active)`.
- **Retention:** Indefinite (deactivate via `is_active = false`).

### 3.2 `accounts`
- **Purpose:** Custody, brokerage, mutual-fund folio, bank/cash, or crypto wallet container belonging to a portfolio.
- **Columns:**
  - `id` `UUID` PK
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `portfolio_id` `UUID` NOT NULL FK → `portfolios.id` (`ON DELETE RESTRICT`)
  - `broker_connection_id` `UUID` NULL FK → `broker_connections.id` (`ON DELETE SET NULL`)
  - `account_type` `VARCHAR(32)` NOT NULL
  - `institution_name` `VARCHAR(100)` NOT NULL (e.g., `Groww`, `CAMS`, `KFintech`, `IBKR`, `CoinDCX`)
  - `label` `VARCHAR(100)` NOT NULL
  - `external_ref_encrypted` `TEXT` NULL *(Fernet-encrypted folio / demat BOID / wallet reference via `SecretCipher`)*
  - `external_ref_masked` `VARCHAR(32)` NULL *(e.g., `****1234` via `mask_reference()`)*
  - `base_currency` `VARCHAR(3)` NOT NULL DEFAULT `'INR'`
  - `is_active` `BOOLEAN` NOT NULL DEFAULT `true`
  - `metadata_json` `JSONB` NOT NULL DEFAULT `'{}'`
  - `created_at`, `updated_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(portfolio_id, label)`; `CHECK (account_type IN ('demat_equity','mf_folio','global_brokerage','crypto_exchange','crypto_wallet','cash_broker','cash_bank','retirement'))`; `CHECK (char_length(base_currency) = 3 AND base_currency = upper(base_currency))`. Composite `UNIQUE(id, user_id, portfolio_id)` for optional composite FK defense-in-depth!
- **Indexes:** `ix_accounts_user_portfolio ON (user_id, portfolio_id, is_active)`.
- **Retention:** Indefinite.

### 3.3 `asset_categories`
- **Purpose:** Reference metadata defining accounting behavior defaults for each of the 7 asset classes (and optional sub-classes).
- **Columns:**
  - `id` `UUID` PK
  - `code` `VARCHAR(32)` NOT NULL UNIQUE (`IN_EQUITY`, `GLOBAL_EQUITY`, `IN_MUTUAL_FUND`, `GLOBAL_MUTUAL_FUND`, `ETF_IN`, `ETF_GLOBAL`, `CRYPTO`, `CASH`)
  - `name` `VARCHAR(80)` NOT NULL
  - `asset_group` `VARCHAR(24)` NOT NULL
  - `default_allows_fractional` `BOOLEAN` NOT NULL
  - `default_quantity_scale` `SMALLINT` NOT NULL
  - `default_valuation_basis` `VARCHAR(24)` NOT NULL
  - `default_stale_hours` `INTEGER` NOT NULL
  - `default_tax_basis_method` `VARCHAR(24)` NOT NULL DEFAULT `'fifo'`
  - `default_perf_basis_method` `VARCHAR(24)` NOT NULL DEFAULT `'weighted_average'`
  - `settlement_days` `SMALLINT` NOT NULL DEFAULT `0`
  - `created_at`, `updated_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `CHECK (asset_group IN ('equity','mutual_fund','etf','crypto','cash'))`; `CHECK (default_quantity_scale BETWEEN 0 AND 12)`; `CHECK (default_valuation_basis IN ('market_close','nav_eod','spot_24x7','par_value'))`; `CHECK (default_stale_hours > 0)`.
- **Retention:** Reference data (indefinite; seeded in Task 3.2 migration).

### 3.4 `financial_instruments`
- **Purpose:** Canonical identity of every security, mutual fund scheme, ETF, crypto asset, or cash currency instrument.
- **Columns:**
  - `id` `UUID` PK
  - `category_id` `UUID` NOT NULL FK → `asset_categories.id` (`ON DELETE RESTRICT`)
  - `canonical_symbol` `VARCHAR(48)` NOT NULL
  - `name` `VARCHAR(200)` NOT NULL
  - `exchange_code` `VARCHAR(20)` NOT NULL (e.g., `NSE`, `BSE`, `AMFI`, `NASDAQ`, `NYSE`, `CRYPTO`, `CASH`)
  - `currency` `VARCHAR(3)` NOT NULL
  - `country_code` `VARCHAR(2)` NULL (ISO-3166 alpha-2)
  - `sector` `VARCHAR(80)` NULL
  - `allows_fractional` `BOOLEAN` NOT NULL
  - `quantity_scale` `SMALLINT` NOT NULL
  - `valuation_basis` `VARCHAR(24)` NOT NULL
  - `allows_short` `BOOLEAN` NOT NULL DEFAULT `false`
  - `is_active` `BOOLEAN` NOT NULL DEFAULT `true`
  - `metadata_json` `JSONB` NOT NULL DEFAULT `'{}'` *(MF scheme metadata: `amc_name`, `plan_type`, `option_type`, `category`, `rta`, `benchmark`, `expense_ratio_str`, `exit_load_json`, `isin_growth`, `isin_idcw`)*
  - `created_at`, `updated_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(exchange_code, canonical_symbol, currency)`; `CHECK (quantity_scale BETWEEN 0 AND 12)`; `CHECK (char_length(currency) = 3 AND currency = upper(currency))`; `CHECK (valuation_basis IN ('market_close','nav_eod','spot_24x7','par_value'))`.
- **Indexes:** `ix_financial_instruments_category ON (category_id, is_active)`; `ix_financial_instruments_exchange_symbol ON (exchange_code, canonical_symbol)`.
- **Retention:** Indefinite (delisted/merged instruments marked `is_active = false`).

### 3.5 `instrument_identifiers`
- **Purpose:** Time-bounded external identifiers (ISIN, AMFI code, NSE ticker, BSE scrip code, CUSIP, FIGI, Yahoo symbol, CoinGecko ID, RTA scheme code).
- **Columns:**
  - `id` `UUID` PK
  - `instrument_id` `UUID` NOT NULL FK → `financial_instruments.id` (`ON DELETE RESTRICT`)
  - `id_type` `VARCHAR(24)` NOT NULL (`isin`, `amfi_code`, `nse_symbol`, `bse_scrip`, `yahoo_ticker`, `cusip`, `figi`, `coingecko_id`, `rta_code`, `groww_symbol`, `other`)
  - `id_value` `VARCHAR(80)` NOT NULL
  - `effective_from` `DATE` NOT NULL DEFAULT `'1900-01-01'`
  - `effective_to` `DATE` NULL
  - `is_primary` `BOOLEAN` NOT NULL DEFAULT `false`
  - `created_at`, `updated_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(id_type, id_value, effective_from)`; `CHECK (effective_to IS NULL OR effective_to >= effective_from)`.
- **Indexes:** `ix_instrument_identifiers_lookup ON (id_type, id_value)`; `ix_instrument_identifiers_instrument ON (instrument_id, id_type)`.
- **Retention:** Indefinite (preserves historical symbol/ISIN lookups after renames/mergers).

### 3.6 `transactions`
- **Purpose:** Immutable header record for every financial event posted to the double-entry ledger.
- **Columns:**
  - `id` `UUID` PK
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `portfolio_id` `UUID` NOT NULL FK → `portfolios.id` (`ON DELETE RESTRICT`)
  - `account_id` `UUID` NOT NULL FK → `accounts.id` (`ON DELETE RESTRICT`)
  - `txn_type` `VARCHAR(24)` NOT NULL *(16 canonical types — see [`TRANSACTION_TAXONOMY.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/TRANSACTION_TAXONOMY.md))*
  - `txn_subtype` `VARCHAR(32)` NULL *(e.g., `sip`, `lump_sum`, `redemption`, `switch_in`, `switch_out`, `idcw_payout`, `idcw_reinvest`, `drip`, `cash_in_lieu`)*
  - `status` `VARCHAR(16)` NOT NULL DEFAULT `'posted'`
  - `trade_date` `DATE` NOT NULL
  - `settlement_date` `DATE` NULL
  - `effective_at` `TIMESTAMPTZ` NOT NULL *(exact UTC event timestamp; crypto 24/7 precision, EOD timestamp for MF/equities)*
  - `sequence_no` `BIGINT` NOT NULL *(deterministic intra-day ordering tie-breaker per portfolio)*
  - `currency` `VARCHAR(3)` NOT NULL *(primary transaction currency)*
  - `fx_rate_to_base` `NUMERIC(20,10)` NOT NULL DEFAULT `1` *(1 txn currency = X portfolio base currency)*
  - `base_currency` `VARCHAR(3)` NOT NULL
  - `gross_amount` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `total_fees` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `total_taxes` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `net_amount` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `is_external_cash_flow` `BOOLEAN` NOT NULL DEFAULT `false` *(true ONLY for `DEPOSIT`, `WITHDRAWAL`, external portfolio `TRANSFER_IN`/`TRANSFER_OUT`)*
  - `source_type` `VARCHAR(24)` NOT NULL (`manual`, `groww_csv`, `groww_xlsx`, `cas_cams`, `cas_kfintech`, `cas_nsdl_cdsl`, `generic_csv`, `broker_sync`, `corporate_action`, `system_reversal`, `adjustment`)
  - `import_id` `UUID` NULL FK → `external_imports.id` (`ON DELETE RESTRICT`)
  - `import_record_id` `UUID` NULL FK → `import_records.id` (`ON DELETE RESTRICT`)
  - `corporate_action_id` `UUID` NULL FK → `corporate_actions.id` (`ON DELETE RESTRICT`)
  - `external_ref_id` `VARCHAR(120)` NULL *(broker order/trade ID — passive historical reference only)*
  - `correlation_id` `UUID` NULL *(links paired legs like MF `SWITCH_OUT`+`SWITCH_IN`, crypto swap, `ACCOUNT` transfer)*
  - `reverses_txn_id` `UUID` NULL FK → `transactions.id` (`ON DELETE RESTRICT`)
  - `is_reversal` `BOOLEAN` NOT NULL DEFAULT `false`
  - `dedup_hash` `VARCHAR(64)` NOT NULL *(SHA-256 deterministic idempotency key)*
  - `notes` `TEXT` NULL *(required for `ADJUSTMENT` and `REVERSAL`)*
  - `metadata_json` `JSONB` NOT NULL DEFAULT `'{}'`
  - `created_at` `TIMESTAMPTZ` NOT NULL *(no `updated_at` — immutable!)*
- **Constraints:**
  - `UNIQUE(portfolio_id, dedup_hash)`
  - `UNIQUE(reverses_txn_id)` *(a transaction can be reversed at most once)*
  - `UNIQUE(portfolio_id, trade_date, sequence_no)`
  - `CHECK (fx_rate_to_base > 0)`
  - `CHECK (status IN ('posted'))` *(committed rows are always posted; reversal is a separate row pointing via `reverses_txn_id`)*
  - `CHECK (txn_type IN ('BUY','SELL','DEPOSIT','WITHDRAWAL','DIVIDEND','INTEREST','FEES','TAX','SPLIT','BONUS','MERGER','REINVESTMENT','TRANSFER_IN','TRANSFER_OUT','ADJUSTMENT','REVERSAL'))`
  - `CHECK (NOT is_reversal OR (reverses_txn_id IS NOT NULL AND notes IS NOT NULL AND length(btrim(notes)) > 0))`
  - `CHECK (txn_type != 'ADJUSTMENT' OR (notes IS NOT NULL AND length(btrim(notes)) > 0))`
  - `CHECK (gross_amount >= 0 AND total_fees >= 0 AND total_taxes >= 0)`
  - `CHECK (settlement_date IS NULL OR settlement_date >= trade_date)`
  - **Composite FK:** `(account_id, user_id, portfolio_id)` → `accounts(id, user_id, portfolio_id)` prevents cross-user/cross-portfolio mismatch!
- **DB Trigger:** `trg_transactions_immutable` (`BEFORE UPDATE OR DELETE`) rejects all mutation and deletion unconditionally.
- **Indexes:** `ix_transactions_portfolio_date ON (portfolio_id, trade_date, sequence_no)`; `ix_transactions_account_date ON (account_id, trade_date)`; `ix_transactions_user_type ON (user_id, txn_type, trade_date)`; `ix_transactions_correlation ON (correlation_id) WHERE correlation_id IS NOT NULL`; `ix_transactions_import ON (import_id) WHERE import_id IS NOT NULL`.
- **Retention:** **Indefinite (permanent immutable ledger).**

### 3.7 `transaction_entries`
- **Purpose:** Double-entry journal legs. Every `transaction` has ≥ 2 legs whose debits equal credits per currency (`SUM(debit) = SUM(credit)`).
- **Columns:**
  - `id` `UUID` PK
  - `transaction_id` `UUID` NOT NULL FK → `transactions.id` (`ON DELETE RESTRICT`)
  - `line_no` `SMALLINT` NOT NULL (`>= 1`)
  - `entry_account_type` `VARCHAR(24)` NOT NULL (`CASH`, `ASSET_POSITION`, `COST_BASIS_CLEARING`, `EXTERNAL_CAPITAL`, `INCOME_DIVIDEND`, `INCOME_INTEREST`, `EXPENSE_FEE`, `EXPENSE_TAX`, `REALIZED_GAIN_LOSS`, `FX_GAIN_LOSS`, `CORPORATE_ACTION_CLEARING`, `ADJUSTMENT_SUSPENSE`)
  - `instrument_id` `UUID` NULL FK → `financial_instruments.id` (`ON DELETE RESTRICT`) *(required for `ASSET_POSITION`, nullable for pure fiat entries)*
  - `direction` `VARCHAR(6)` NOT NULL (`DEBIT`, `CREDIT`)
  - `quantity` `NUMERIC(28,12)` NOT NULL DEFAULT `0` *(asset units moved; `0` for pure cash/income/expense legs)*
  - `unit_price` `NUMERIC(24,10)` NULL *(execution price / NAV / cost rate per unit)*
  - `amount` `NUMERIC(24,6)` NOT NULL *(always non-negative; direction determines sign)*
  - `currency` `VARCHAR(3)` NOT NULL
  - `fx_rate_to_base` `NUMERIC(20,10)` NOT NULL DEFAULT `1`
  - `base_amount` `NUMERIC(24,6)` NOT NULL *(exact amount in portfolio base currency)*
  - `base_currency` `VARCHAR(3)` NOT NULL
  - `memo` `VARCHAR(255)` NULL
  - `created_at` `TIMESTAMPTZ` NOT NULL *(immutable)*
- **Constraints:**
  - `UNIQUE(transaction_id, line_no)`
  - `CHECK (direction IN ('DEBIT','CREDIT'))`
  - `CHECK (amount >= 0 AND base_amount >= 0 AND quantity >= 0)`
  - `CHECK (fx_rate_to_base > 0)`
  - `CHECK (line_no >= 1)`
  - `CHECK (entry_account_type != 'ASSET_POSITION' OR instrument_id IS NOT NULL)`
- **DB Trigger:**
  1. `trg_transaction_entries_immutable` (`BEFORE UPDATE OR DELETE`) rejects mutation/deletion.
  2. **Deferred Constraint Trigger** (`CONSTRAINT TRIGGER ... DEFERRABLE INITIALLY DEFERRED` after `INSERT` on `transaction_entries` / `transactions`): verifies `COUNT(*) >= 2` and for every `currency` within the transaction, `SUM(CASE WHEN direction='DEBIT' THEN amount ELSE -amount END) = 0`, AND in `base_currency` `SUM(CASE WHEN direction='DEBIT' THEN base_amount ELSE -base_amount END) = 0`. *(Exception: pure non-monetary `SPLIT`/`BONUS` unit-only memo entries must still balance value = `0.00`.)*
- **Indexes:** `ix_txn_entries_txn ON (transaction_id)`; `ix_txn_entries_instrument ON (instrument_id, created_at) WHERE instrument_id IS NOT NULL`; `ix_txn_entries_account_type ON (entry_account_type)`.
- **Retention:** **Indefinite.**

### 3.8 `transaction_fees`
- **Purpose:** Itemized breakdown of brokerage, statutory Indian charges (STT, exchange, SEBI, stamp duty, GST, DP), exit loads, foreign withholding taxes, TDS, and crypto network/gas fees.
- **Columns:**
  - `id` `UUID` PK
  - `transaction_id` `UUID` NOT NULL FK → `transactions.id` (`ON DELETE RESTRICT`)
  - `fee_type` `VARCHAR(32)` NOT NULL (`BROKERAGE`, `STT`, `EXCHANGE_TXN_FEE`, `SEBI_FEE`, `STAMP_DUTY`, `GST`, `DP_CHARGE`, `EXIT_LOAD`, `NETWORK_GAS_FEE`, `TDS`, `FOREIGN_WITHHOLDING_TAX`, `SECURITIES_TAX`, `CLEARING_FEE`, `FX_SPREAD`, `OTHER_FEE`, `OTHER_TAX`)
  - `is_tax` `BOOLEAN` NOT NULL DEFAULT `false`
  - `capitalized_in_cost` `BOOLEAN` NOT NULL DEFAULT `false` *(policy flag indicating whether included in acquisition cost basis — varies by asset/tax rule)*
  - `amount` `NUMERIC(24,6)` NOT NULL
  - `currency` `VARCHAR(3)` NOT NULL
  - `fx_rate_to_base` `NUMERIC(20,10)` NOT NULL DEFAULT `1`
  - `base_amount` `NUMERIC(24,6)` NOT NULL
  - `base_currency` `VARCHAR(3)` NOT NULL
  - `fee_instrument_id` `UUID` NULL FK → `financial_instruments.id` *(optional: crypto asset paid as gas fee)*
  - `fee_instrument_qty` `NUMERIC(28,12)` NULL
  - `notes` `VARCHAR(255)` NULL
  - `created_at` `TIMESTAMPTZ` NOT NULL *(immutable)*
- **Constraints:** `CHECK (amount >= 0 AND base_amount >= 0 AND fx_rate_to_base > 0)`; `CHECK (fee_instrument_qty IS NULL OR fee_instrument_qty >= 0)`.
- **DB Trigger:** `trg_transaction_fees_immutable` (`BEFORE UPDATE OR DELETE`).
- **Indexes:** `ix_txn_fees_txn ON (transaction_id)`; `ix_txn_fees_type ON (fee_type, is_tax)`.
- **Retention:** **Indefinite.**

### 3.9 `corporate_actions`
- **Purpose:** Canonical record of issuer corporate actions affecting holdings, quantities, cost basis, or identifiers.
- **Columns:**
  - `id` `UUID` PK
  - `instrument_id` `UUID` NOT NULL FK → `financial_instruments.id` (`ON DELETE RESTRICT`)
  - `target_instrument_id` `UUID` NULL FK → `financial_instruments.id` (`ON DELETE RESTRICT`) *(for merger, demerger, spin-off, ISIN replacement)*
  - `action_type` `VARCHAR(24)` NOT NULL (`SPLIT`, `REVERSE_SPLIT`, `BONUS`, `DIVIDEND`, `DIVIDEND_REINVEST`, `MERGER`, `DEMERGER`, `RIGHTS_ISSUE`, `SYMBOL_CHANGE`, `ISIN_CHANGE`)
  - `announcement_date` `DATE` NULL
  - `ex_date` `DATE` NOT NULL
  - `record_date` `DATE` NULL
  - `allotment_date` `DATE` NULL *(critical for Indian bonus holding period!)*
  - `pay_date` `DATE` NULL
  - `ratio_numerator` `NUMERIC(20,10)` NULL *(e.g., `5` in `5:1` split)*
  - `ratio_denominator` `NUMERIC(20,10)` NULL *(e.g., `1` in `5:1` split)*
  - `cost_allocation_ratio` `NUMERIC(20,10)` NULL *(e.g., demerger resulting-company cost fraction `0.2500000000`)*
  - `cash_per_unit` `NUMERIC(24,10)` NULL
  - `currency` `VARCHAR(3)` NULL
  - `issue_price_per_unit` `NUMERIC(24,10)` NULL *(rights issue subscription price)*
  - `cash_in_lieu_policy` `VARCHAR(24)` NOT NULL DEFAULT `'book_cash'`
  - `source_type` `VARCHAR(24)` NOT NULL (`provider_feed`, `exchange_filing`, `manual`, `cas_inferred`)
  - `provider_id` `UUID` NULL FK → `data_providers.id` (`ON DELETE SET NULL`)
  - `external_event_key` `VARCHAR(120)` NOT NULL *(idempotency key)*
  - `status` `VARCHAR(20)` NOT NULL DEFAULT `'pending'` (`pending`, `applied`, `reversed`, `ignored`)
  - `notes` `TEXT` NULL
  - `metadata_json` `JSONB` NOT NULL DEFAULT `'{}'`
  - `created_at`, `updated_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(instrument_id, action_type, ex_date, external_event_key)`; `CHECK (ratio_numerator IS NULL OR ratio_numerator > 0)`; `CHECK (ratio_denominator IS NULL OR ratio_denominator > 0)`; `CHECK (cost_allocation_ratio IS NULL OR (cost_allocation_ratio >= 0 AND cost_allocation_ratio <= 1))`.
- **Indexes:** `ix_corp_actions_instrument_ex ON (instrument_id, ex_date)`; `ix_corp_actions_status ON (status, ex_date)`.
- **Retention:** Indefinite.

### 3.10 `dividend_records`
- **Purpose:** Structured record of cash dividends, Indian MF IDCW payouts/reinvestments, and global dividend tax withholding for income reporting & yield analytics.
- **Columns:**
  - `id` `UUID` PK
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `portfolio_id` `UUID` NOT NULL FK → `portfolios.id` (`ON DELETE RESTRICT`)
  - `account_id` `UUID` NOT NULL FK → `accounts.id` (`ON DELETE RESTRICT`)
  - `instrument_id` `UUID` NOT NULL FK → `financial_instruments.id` (`ON DELETE RESTRICT`)
  - `corporate_action_id` `UUID` NULL FK → `corporate_actions.id` (`ON DELETE SET NULL`)
  - `transaction_id` `UUID` NOT NULL UNIQUE FK → `transactions.id` (`ON DELETE RESTRICT`)
  - `dividend_type` `VARCHAR(24)` NOT NULL (`CASH_DIVIDEND`, `INTERIM`, `FINAL`, `SPECIAL`, `IDCW_PAYOUT`, `IDCW_REINVEST`, `DRIP`, `INTEREST_DIST`)
  - `ex_date` `DATE` NULL
  - `record_date` `DATE` NULL
  - `pay_date` `DATE` NOT NULL
  - `eligible_quantity` `NUMERIC(28,12)` NULL
  - `rate_per_unit` `NUMERIC(24,10)` NULL
  - `gross_amount` `NUMERIC(24,6)` NOT NULL
  - `tax_withheld` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `net_amount` `NUMERIC(24,6)` NOT NULL
  - `currency` `VARCHAR(3)` NOT NULL
  - `fx_rate_to_base` `NUMERIC(20,10)` NOT NULL DEFAULT `1`
  - `net_amount_base` `NUMERIC(24,6)` NOT NULL
  - `base_currency` `VARCHAR(3)` NOT NULL
  - `reinvested_units` `NUMERIC(28,12)` NULL
  - `reinvested_nav` `NUMERIC(24,10)` NULL
  - `created_at` `TIMESTAMPTZ` NOT NULL *(immutable)*
- **Constraints:** `CHECK (gross_amount >= 0 AND tax_withheld >= 0 AND net_amount >= 0 AND net_amount = gross_amount - tax_withheld)`; `CHECK (fx_rate_to_base > 0)`.
- **Indexes:** `ix_dividend_records_portfolio_pay ON (portfolio_id, pay_date)`; `ix_dividend_records_instrument ON (instrument_id, pay_date)`.
- **Retention:** Indefinite.

### 3.11 `cash_balances`
- **Purpose:** Fast, rebuildable per-account, per-currency cash balance projection derived deterministically from `transaction_entries` (`entry_account_type = 'CASH'`).
- **Columns:**
  - `id` `UUID` PK
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `portfolio_id` `UUID` NOT NULL FK → `portfolios.id` (`ON DELETE RESTRICT`)
  - `account_id` `UUID` NOT NULL FK → `accounts.id` (`ON DELETE RESTRICT`)
  - `currency` `VARCHAR(3)` NOT NULL
  - `available_balance` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `unsettled_balance` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `as_of_date` `DATE` NOT NULL
  - `last_txn_id` `UUID` NULL FK → `transactions.id` (`ON DELETE SET NULL`)
  - `recomputed_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(account_id, currency)`; `CHECK (char_length(currency) = 3 AND currency = upper(currency))`.
  - *Note:* No hard `>= 0` DB check by default because imported broker statements occasionally arrive with out-of-order cash timing (e.g., buy imported before deposit); negative cash triggers a **reconciliation warning**, not silent failure, unless user enables strict cash-overdraft mode per account.
- **Indexes:** `ix_cash_balances_portfolio ON (portfolio_id, currency)`.
- **Retention:** Rebuildable projection (current state; historical curves stored in `portfolio_valuations`).

### 3.12 `position_snapshots`
- **Purpose:** Dated, rebuildable holding projection per `(portfolio_id, account_id, instrument_id, as_of_date)` with cost basis, market valuation, unrealized P&L, and provenance.
- **Columns:**
  - `id` `UUID` PK
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `portfolio_id` `UUID` NOT NULL FK → `portfolios.id` (`ON DELETE RESTRICT`)
  - `account_id` `UUID` NOT NULL FK → `accounts.id` (`ON DELETE RESTRICT`)
  - `instrument_id` `UUID` NOT NULL FK → `financial_instruments.id` (`ON DELETE RESTRICT`)
  - `as_of_date` `DATE` NOT NULL
  - `is_latest` `BOOLEAN` NOT NULL DEFAULT `false`
  - `quantity` `NUMERIC(28,12)` NOT NULL
  - `avg_cost_native` `NUMERIC(24,10)` NOT NULL DEFAULT `0`
  - `avg_cost_base` `NUMERIC(24,10)` NOT NULL DEFAULT `0`
  - `cost_basis_native` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `cost_basis_base` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `native_currency` `VARCHAR(3)` NOT NULL
  - `base_currency` `VARCHAR(3)` NOT NULL
  - `market_price_native` `NUMERIC(24,10)` NULL *(NULL if price missing — NEVER fabricated!)*
  - `price_history_id` `BIGINT` NULL FK → `price_history.id` (`ON DELETE SET NULL`)
  - `price_timestamp` `TIMESTAMPTZ` NULL
  - `fx_rate_used` `NUMERIC(20,10)` NULL
  - `fx_rate_id` `BIGINT` NULL FK → `currency_exchange_rates.id` (`ON DELETE SET NULL`)
  - `market_value_native` `NUMERIC(24,6)` NULL
  - `market_value_base` `NUMERIC(24,6)` NULL
  - `unrealized_pnl_native` `NUMERIC(24,6)` NULL
  - `unrealized_pnl_base` `NUMERIC(24,6)` NULL
  - `unrealized_fx_pnl_base` `NUMERIC(24,6)` NULL
  - `realized_pnl_cum_base` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `dividends_cum_base` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `freshness_status` `VARCHAR(16)` NOT NULL (`FRESH`, `DELAYED`, `STALE`, `MISSING`)
  - `valuation_status` `VARCHAR(16)` NOT NULL (`COMPLETE`, `ESTIMATED`, `INCOMPLETE`)
  - `recomputed_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(portfolio_id, account_id, instrument_id, as_of_date)`; `CHECK (quantity >= 0)` *(for non-short instruments; enforced in service layer using `financial_instruments.allows_short`)*; `CHECK (freshness_status IN ('FRESH','DELAYED','STALE','MISSING'))`; `CHECK (valuation_status IN ('COMPLETE','ESTIMATED','INCOMPLETE'))`.
- **Indexes:** `ix_pos_snap_latest ON (portfolio_id, is_latest) WHERE is_latest = true`; `ix_pos_snap_user_date ON (user_id, as_of_date)`.
- **Retention:** Latest snapshot always kept; historical daily snapshots kept indefinitely (compact: ~30–100 rows/day for typical personal portfolio).

### 3.13 `price_history`
- **Purpose:** Historical and latest market prices, Indian/global mutual fund NAVs, and crypto spot prices with explicit source attribution and adjustment metadata.
- **Columns:**
  - `id` `BIGSERIAL` PK
  - `instrument_id` `UUID` NOT NULL FK → `financial_instruments.id` (`ON DELETE RESTRICT`)
  - `provider_id` `UUID` NOT NULL FK → `data_providers.id` (`ON DELETE RESTRICT`)
  - `price_date` `DATE` NOT NULL
  - `price_timestamp` `TIMESTAMPTZ` NOT NULL *(exact quote/NAV/UTC spot time)*
  - `interval` `VARCHAR(8)` NOT NULL DEFAULT `'1D'` (`1D`, `1H`, `SPOT`, `NAV`)
  - `price_type` `VARCHAR(16)` NOT NULL (`EOD_CLOSE`, `NAV`, `SPOT`, `DELAYED`, `MANUAL`)
  - `is_adjusted` `BOOLEAN` NOT NULL DEFAULT `false` *(never mix adjusted and raw prices!)*
  - `open_price` `NUMERIC(24,10)` NULL
  - `high_price` `NUMERIC(24,10)` NULL
  - `low_price` `NUMERIC(24,10)` NULL
  - `close_price` `NUMERIC(24,10)` NOT NULL *(canonical price/NAV)*
  - `volume` `NUMERIC(28,6)` NULL
  - `currency` `VARCHAR(3)` NOT NULL
  - `is_latest` `BOOLEAN` NOT NULL DEFAULT `false`
  - `fetched_at` `TIMESTAMPTZ` NOT NULL
  - `parquet_ref` `VARCHAR(255)` NULL *(optional pointer for future bulk OHLCV offload)*
  - `checksum_sha256` `VARCHAR(64)` NULL
- **Constraints:** `UNIQUE(instrument_id, provider_id, price_timestamp, interval, is_adjusted)`; `CHECK (close_price >= 0)`; `CHECK (price_type IN ('EOD_CLOSE','NAV','SPOT','DELAYED','MANUAL'))`; `CHECK (open_price IS NULL OR open_price >= 0)`.
- **Indexes:** `ix_price_history_latest ON (instrument_id, is_adjusted, is_latest) WHERE is_latest = true`; `ix_price_history_inst_date ON (instrument_id, price_date DESC, price_type)`.
- **Retention:** Indefinite for `1D`/`NAV`/`MANUAL` rows in held instruments; optional pruning/Parquet archive for intraday `1H`/`SPOT` rows > 90 days.

### 3.14 `currency_exchange_rates`
- **Purpose:** Dated FX conversion rates between ISO-4217 currencies (and explicit crypto-fiat/stablecoin rates stored via ticker code convention in separate quote lookup or 3–5 char extension — note below).
- **Columns:**
  - `id` `BIGSERIAL` PK
  - `base_currency` `VARCHAR(10)` NOT NULL *(supports `USD`, `INR`, `EUR`, and stablecoins like `USDT` without pretending `USDT = USD`)*
  - `quote_currency` `VARCHAR(10)` NOT NULL
  - `rate` `NUMERIC(20,10)` NOT NULL *(`1 base_currency = rate quote_currency`)*
  - `rate_date` `DATE` NOT NULL
  - `rate_timestamp` `TIMESTAMPTZ` NOT NULL
  - `rate_type` `VARCHAR(16)` NOT NULL (`REFERENCE_EOD`, `SPOT`, `MANUAL`, `INVERSE_DERIVED`)
  - `provider_id` `UUID` NOT NULL FK → `data_providers.id` (`ON DELETE RESTRICT`)
  - `is_latest` `BOOLEAN` NOT NULL DEFAULT `false`
  - `fetched_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(base_currency, quote_currency, rate_date, provider_id, rate_type)`; `CHECK (rate > 0)`; `CHECK (base_currency <> quote_currency)`; `CHECK (base_currency = upper(base_currency) AND quote_currency = upper(quote_currency))`.
- **Indexes:** `ix_fx_rates_pair_date ON (base_currency, quote_currency, rate_date DESC)`; `ix_fx_rates_latest ON (base_currency, quote_currency) WHERE is_latest = true`.
- **Retention:** Indefinite.

### 3.15 `portfolio_valuations`
- **Purpose:** Dated portfolio-level summary combining all valued positions, cash balances, external cash flows, P&L, allocation breakdown, return metrics, and explicit data-completeness flags.
- **Columns:**
  - `id` `UUID` PK
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `portfolio_id` `UUID` NOT NULL FK → `portfolios.id` (`ON DELETE RESTRICT`)
  - `valuation_date` `DATE` NOT NULL
  - `base_currency` `VARCHAR(3)` NOT NULL
  - `total_market_value` `NUMERIC(24,6)` NULL *(NULL if any material position lacks a price and policy forbids partial sum as authoritative)*
  - `valued_market_value` `NUMERIC(24,6)` NOT NULL *(sum of positions with available prices)*
  - `cash_value` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `total_invested_net` `NUMERIC(24,6)` NOT NULL *(cumulative external deposits minus withdrawals)*
  - `total_cost_basis` `NUMERIC(24,6)` NOT NULL
  - `unrealized_pnl` `NUMERIC(24,6)` NULL
  - `realized_pnl_cum` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `dividends_cum` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `fees_cum` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `taxes_cum` `NUMERIC(24,6)` NOT NULL DEFAULT `0`
  - `xirr` `NUMERIC(14,8)` NULL
  - `cagr` `NUMERIC(14,8)` NULL
  - `twr_cumulative` `NUMERIC(14,8)` NULL
  - `mwr_cumulative` `NUMERIC(14,8)` NULL
  - `completeness_status` `VARCHAR(16)` NOT NULL (`COMPLETE`, `ESTIMATED`, `INCOMPLETE`)
  - `missing_price_count` `INTEGER` NOT NULL DEFAULT `0`
  - `stale_price_count` `INTEGER` NOT NULL DEFAULT `0`
  - `missing_fx_count` `INTEGER` NOT NULL DEFAULT `0`
  - `allocation_json` `JSONB` NOT NULL DEFAULT `'{}'` *(breakdown by asset class, currency, sector — values stored as decimal strings)*
  - `warnings_json` `JSONB` NOT NULL DEFAULT `'[]'` *(structured stale/missing price warnings propagated to UI & future AI)*
  - `computed_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(portfolio_id, valuation_date)`; `CHECK (completeness_status IN ('COMPLETE','ESTIMATED','INCOMPLETE'))`; `CHECK (missing_price_count >= 0 AND stale_price_count >= 0 AND missing_fx_count >= 0)`.
- **Indexes:** `ix_portfolio_valuations_date ON (user_id, portfolio_id, valuation_date DESC)`.
- **Retention:** Indefinite.

### 3.16 `external_imports`
- **Purpose:** Batch-level record of every uploaded or fetched external file/feed (Groww CSV/XLSX, CAMS/KFintech/NSDL/CDSL CAS PDF, generic CSV/Excel, future read-only broker API sync).
- **Columns:**
  - `id` `UUID` PK
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `portfolio_id` `UUID` NOT NULL FK → `portfolios.id` (`ON DELETE RESTRICT`)
  - `account_id` `UUID` NULL FK → `accounts.id` (`ON DELETE SET NULL`)
  - `broker_connection_id` `UUID` NULL FK → `broker_connections.id` (`ON DELETE SET NULL`)
  - `provider_id` `UUID` NULL FK → `data_providers.id` (`ON DELETE SET NULL`)
  - `source_type` `VARCHAR(24)` NOT NULL (`groww_csv`, `groww_xlsx`, `groww_pdf`, `cas_cams`, `cas_kfintech`, `cas_nsdl_cdsl`, `generic_csv`, `generic_xlsx`, `broker_sync`, `manual_nav`)
  - `original_filename` `VARCHAR(255)` NULL *(sanitized basename only — no path traversal)*
  - `file_sha256` `VARCHAR(64)` NOT NULL
  - `file_size_bytes` `BIGINT` NOT NULL
  - `mime_type` `VARCHAR(100)` NULL
  - `vault_path_encrypted` `TEXT` NULL *(encrypted pointer to Fernet-encrypted blob in local vault)*
  - `statement_from` `DATE` NULL
  - `statement_to` `DATE` NULL
  - `parser_version` `VARCHAR(32)` NOT NULL
  - `status` `VARCHAR(20)` NOT NULL (`UPLOADED`, `PARSED`, `VALIDATED`, `PREVIEWED`, `COMMITTED`, `PARTIALLY_FAILED`, `FAILED`, `CANCELLED`)
  - `total_rows` `INTEGER` NOT NULL DEFAULT `0`
  - `valid_rows` `INTEGER` NOT NULL DEFAULT `0`
  - `duplicate_rows` `INTEGER` NOT NULL DEFAULT `0`
  - `error_rows` `INTEGER` NOT NULL DEFAULT `0`
  - `committed_rows` `INTEGER` NOT NULL DEFAULT `0`
  - `error_summary` `TEXT` NULL *(redacted — zero PAN/raw financial lines!)*
  - `summary_json` `JSONB` NOT NULL DEFAULT `'{}'`
  - `created_at`, `updated_at` `TIMESTAMPTZ` NOT NULL
  - `committed_at` `TIMESTAMPTZ` NULL
- **Constraints:** `UNIQUE(user_id, file_sha256)` *(prevents duplicate file import)*; `CHECK (file_size_bytes >= 0)`; `CHECK (status IN ('UPLOADED','PARSED','VALIDATED','PREVIEWED','COMMITTED','PARTIALLY_FAILED','FAILED','CANCELLED'))`; `CHECK (statement_to IS NULL OR statement_from IS NULL OR statement_to >= statement_from)`.
- **Indexes:** `ix_external_imports_user_status ON (user_id, status, created_at DESC)`.
- **Retention:** Indefinite metadata; encrypted vault blobs retained per user backup/retention policy.

### 3.17 `import_records`
- **Purpose:** Row-level staging record inside an `external_imports` batch. Enables partial failures, duplicate flagging, human preview, and exact source-to-ledger provenance.
- **Columns:**
  - `id` `UUID` PK
  - `import_id` `UUID` NOT NULL FK → `external_imports.id` (`ON DELETE RESTRICT`)
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `row_number` `INTEGER` NOT NULL (`>= 1`)
  - `record_kind` `VARCHAR(20)` NOT NULL (`transaction`, `holding_snapshot`, `cash_balance`, `corporate_action`, `dividend`, `unknown`)
  - `raw_payload_encrypted` `TEXT` NOT NULL *(Fernet-encrypted raw row JSON so sensitive folios/PAN/amounts remain encrypted at rest)*
  - `normalized_json` `JSONB` NULL *(canonical pre-ledger structure, masked references only)*
  - `candidate_dedup_hash` `VARCHAR(64)` NULL
  - `status` `VARCHAR(24)` NOT NULL (`STAGED`, `VALID`, `INVALID`, `DUPLICATE_EXACT`, `DUPLICATE_SUSPECTED`, `COMMITTED`, `SKIPPED_BY_USER`)
  - `posted_txn_id` `UUID` NULL FK → `transactions.id` (`ON DELETE RESTRICT`)
  - `validation_errors_json` `JSONB` NOT NULL DEFAULT `'[]'`
  - `created_at`, `updated_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `UNIQUE(import_id, row_number)`; `CHECK (row_number >= 1)`; `CHECK (status IN ('STAGED','VALID','INVALID','DUPLICATE_EXACT','DUPLICATE_SUSPECTED','COMMITTED','SKIPPED_BY_USER'))`.
- **Indexes:** `ix_import_records_status ON (import_id, status)`; `ix_import_records_dedup ON (candidate_dedup_hash) WHERE candidate_dedup_hash IS NOT NULL`.
- **Retention:** Indefinite auditability (encrypted raw payload).

### 3.18 `reconciliation_records`
- **Purpose:** Persistent 3-way reconciliation results comparing Internal Ledger vs Broker Statements vs RTA/Depository CAS holdings/balances. Unmatched rows are **never silently discarded**.
- **Columns:**
  - `id` `UUID` PK
  - `user_id` `UUID` NOT NULL FK → `users.id` (`ON DELETE RESTRICT`)
  - `portfolio_id` `UUID` NOT NULL FK → `portfolios.id` (`ON DELETE RESTRICT`)
  - `account_id` `UUID` NULL FK → `accounts.id` (`ON DELETE SET NULL`)
  - `import_id` `UUID` NULL FK → `external_imports.id` (`ON DELETE SET NULL`)
  - `instrument_id` `UUID` NULL FK → `financial_instruments.id` (`ON DELETE SET NULL`)
  - `as_of_date` `DATE` NOT NULL
  - `reconciliation_scope` `VARCHAR(24)` NOT NULL (`HOLDING_QTY`, `COST_BASIS`, `CASH_BALANCE`, `MISSING_IN_LEDGER`, `MISSING_IN_EXTERNAL`, `FOLIO_MISMATCH`)
  - `source_side` `VARCHAR(24)` NOT NULL (`broker_statement`, `cas_cams`, `cas_kfintech`, `cas_nsdl_cdsl`, `manual_check`)
  - `ledger_value` `NUMERIC(28,12)` NULL
  - `external_value` `NUMERIC(28,12)` NULL
  - `difference` `NUMERIC(28,12)` NULL
  - `tolerance_used` `NUMERIC(28,12)` NOT NULL DEFAULT `0`
  - `unit_or_currency` `VARCHAR(16)` NULL
  - `status` `VARCHAR(24)` NOT NULL (`MATCHED`, `WITHIN_TOLERANCE`, `DISCREPANCY_OPEN`, `RESOLVED_BY_ADJUSTMENT`, `RESOLVED_BY_IMPORT`, `ACCEPTED_VARIANCE`)
  - `resolution_txn_id` `UUID` NULL FK → `transactions.id` (`ON DELETE SET NULL`)
  - `resolution_notes` `TEXT` NULL
  - `resolved_at` `TIMESTAMPTZ` NULL
  - `created_at`, `updated_at` `TIMESTAMPTZ` NOT NULL
- **Constraints:** `CHECK (status IN ('MATCHED','WITHIN_TOLERANCE','DISCREPANCY_OPEN','RESOLVED_BY_ADJUSTMENT','RESOLVED_BY_IMPORT','ACCEPTED_VARIANCE'))`.
- **Indexes:** `ix_recon_open ON (user_id, portfolio_id, status) WHERE status = 'DISCREPANCY_OPEN'`; `ix_recon_import ON (import_id) WHERE import_id IS NOT NULL`.
- **Retention:** Indefinite.

### 3.19 Deferred Extension Table (NOT in initial Task 3.2 migration): `tax_lots` & `tax_lot_disposals`
Documented here to prove the core double-entry ledger requires **zero rewrite** when tax-lot accounting is enabled in Task 3.x / Task 7:
- `tax_lots`: `id (UUID PK)`, `portfolio_id`, `account_id`, `instrument_id`, `opening_txn_id (FK -> transactions)`, `lot_origin (BUY/BONUS/SPLIT/DEMERGER/REINVESTMENT/TRANSFER_IN)`, `acquired_date`, `holding_period_start_date` *(differs for splits/demergers vs bonus!)*, `original_qty NUMERIC(28,12)`, `remaining_qty NUMERIC(28,12)`, `unit_cost_native NUMERIC(24,10)`, `unit_cost_base NUMERIC(24,10)`, `fmv_2018_01_31_base NUMERIC(24,10) NULL` *(Indian equity grandfathering field)*, `tax_rule_version VARCHAR(32)`, `is_closed BOOL`.
- `tax_lot_disposals`: `id (UUID PK)`, `tax_lot_id (FK)`, `disposal_txn_id (FK -> transactions)`, `disposed_date`, `disposed_qty NUMERIC(28,12)`, `proceeds_base NUMERIC(24,6)`, `cost_basis_base NUMERIC(24,6)`, `realized_gain_base NUMERIC(24,6)`, `holding_days INT`, `term_classification VARCHAR(16)` (`STCG`/`LTCG`/`VDA_FLAT`/`UNKNOWN`).

---

## 4. Optional Normalization Trade-Offs

- **Single `mutual_fund_scheme_details` table vs `financial_instruments.metadata_json`:** Keeping MF attributes inside `financial_instruments.metadata_json` (validated via Pydantic) avoids an extra join table in Task 3.2 while preserving all schema invariants. If Task 4 (AMFI sync) needs SQL filtering by `amc_name`, `category`, or `plan_type`, extract `mutual_fund_scheme_details` cleanly as a 1:1 extension FK on `financial_instruments.id`.
- **Composite FK `(account_id, user_id, portfolio_id)`:** Slightly more verbose DDL, **massively** improves security by making cross-user or cross-portfolio transaction insertion structurally impossible inside PostgreSQL itself — even if an application bug forgot a `WHERE user_id = ...` check.
- **No PostgreSQL Row-Level Security (RLS) yet:** Local single-owner deployment primarily enforces isolation via `user_id` scoping + composite FKs + integration tests. RLS remains an optional hardening addition in Task 10 if multi-user household access expands.
