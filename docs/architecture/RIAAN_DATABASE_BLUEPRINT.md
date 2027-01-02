# RIAAN Wealth — Database Design Blueprint

> **Engine:** PostgreSQL 18 (with optional `pgvector` extension for semantic research memory)
> **ORM & Migrations:** SQLAlchemy 2.x + Alembic *(no migrations created in Task 1)*
> **Precision Standard:** All monetary amounts, units, NAVs, prices, fees, taxes, and FX rates use `NUMERIC(28, 10)` or domain-specific fixed `NUMERIC(p, s)` — **never `FLOAT` or `DOUBLE PRECISION` for financial accounting.**
> **Time-Series Offload:** Bulk multi-year OHLCV bars and raw tick/NAV bulk dumps live in **Apache Parquet**; PostgreSQL stores metadata, latest/recent queryable prices, and all transactional/analytical records.

---

## 1. Entity-Relationship Diagram

```mermaid
erDiagram
    USERS ||--o{ USER_SETTINGS : configures
    USERS ||--o{ BROKER_CONNECTIONS : connects
    USERS ||--o{ CAS_IMPORTS : uploads
    USERS ||--o{ TRANSACTIONS : owns
    USERS ||--o{ HOLDINGS : owns
    USERS ||--o{ PORTFOLIO_SNAPSHOTS : captures
    USERS ||--o{ RESEARCH_REPORTS : receives
    USERS ||--o{ RECOMMENDATIONS : receives
    USERS ||--o{ BACKTEST_RUNS : launches
    USERS ||--o{ NOTIFICATIONS : receives
    USERS ||--o{ AUDIT_LOGS : generates
    USERS ||--o{ RESEARCH_MEMORY : owns

    DATA_PROVIDERS ||--o{ MARKET_PRICES : supplies
    DATA_PROVIDERS ||--o{ HISTORICAL_PRICES : indexes
    DATA_PROVIDERS ||--o{ NAV_HISTORY : supplies

    EXCHANGES ||--o{ INSTRUMENTS : lists
    CURRENCIES ||--o{ INSTRUMENTS : prices
    CURRENCIES ||--o{ TRANSACTIONS : denominates
    CURRENCIES ||--o{ FX_RATES : quotes

    INSTRUMENTS ||--o| MUTUAL_FUND_SCHEMES : extends
    INSTRUMENTS ||--o{ MARKET_PRICES : priced_by
    INSTRUMENTS ||--o{ HISTORICAL_PRICES : history_of
    INSTRUMENTS ||--o{ TRANSACTIONS : traded_in
    INSTRUMENTS ||--o{ HOLDINGS : held_in
    INSTRUMENTS ||--o{ CORPORATE_ACTIONS : affects
    INSTRUMENTS ||--o{ TAX_LOTS : tracked_in
    MUTUAL_FUND_SCHEMES ||--o{ NAV_HISTORY : tracks

    BROKER_CONNECTIONS ||--o{ TRANSACTIONS : imports
    BROKER_CONNECTIONS ||--o{ RECONCILIATION_RUNS : reconciles
    CAS_IMPORTS ||--o{ TRANSACTIONS : extracts
    CAS_IMPORTS ||--o{ RECONCILIATION_RUNS : reconciles

    TRANSACTIONS ||--o{ TAX_LOTS : creates_or_consumes
    PORTFOLIO_SNAPSHOTS ||--o{ RISK_METRICS : measures

    RESEARCH_REPORTS ||--o{ AGENT_EXECUTIONS : produced_by
    RESEARCH_REPORTS ||--o{ RECOMMENDATIONS : supports
    AGENT_EXECUTIONS ||--o{ AGENT_MESSAGES : emits
    AGENT_EXECUTIONS ||--o{ AGENT_EXECUTIONS : spawns
    FINANCE_SKILLS }o--o{ AGENT_EXECUTIONS : loaded_by
    BACKTEST_RUNS ||--o{ RISK_METRICS : evaluates
```

---

## 2. Entity Specifications

### 2.1 Identity, Settings & External Connections
| Table | Key Columns | Constraints / Notes |
|---|---|---|
| `users` | `id (UUID PK)`, `email`, `display_name`, `password_hash (Argon2id)`, `is_active`, `created_at` | Local owner + optional family member profiles. |
| `user_settings` | `id (UUID PK)`, `user_id (FK)`, `base_currency (CHAR(3), default 'INR')`, `risk_profile`, `target_allocation_json (JSONB)`, `stale_thresholds_json (JSONB)`, `preferred_ollama_model`, `updated_at` | 1:1 with `users`. |
| `broker_connections` | `id (UUID PK)`, `user_id (FK)`, `broker_code` (`groww`, `manual_csv`, etc.), `access_mode` (CHECK `= 'read_only'`), `secret_ref` (pointer to OS keyring/encrypted vault, **never plaintext**), `status`, `last_synced_at`, `created_at` | Database `CHECK (access_mode = 'read_only')` enforces read-only invariant. |
| `data_providers` | `id (UUID PK)`, `code (UNIQUE)`, `name`, `category` (`free`/`trial`/`manual`/`unofficial`/`paid`), `base_url`, `rate_limit_rpm`, `circuit_state`, `cooldown_until`, `last_success_at`, `is_enabled` | Tracks provider health & fallback ordering. |

### 2.2 Market Reference Data
| Table | Key Columns | Constraints / Notes |
|---|---|---|
| `currencies` | `code (CHAR(3) PK)` (`INR`, `USD`, `EUR`, `BTC` crypto marker separated), `name`, `symbol`, `minor_units` | ISO-4217 reference. |
| `fx_rates` | `id (BIGSERIAL PK)`, `base_currency (FK)`, `quote_currency (FK)`, `rate NUMERIC(20,10)`, `rate_date (DATE)`, `source_provider_id (FK)`, `fetched_at` | `UNIQUE(base_currency, quote_currency, rate_date, source_provider_id)`. |
| `exchanges` | `code (PK)` (`NSE`, `BSE`, `NASDAQ`, `NYSE`, `AMFI`, `CRYPTO`), `name`, `country`, `timezone` (`Asia/Kolkata`, etc.), `session_minutes`, `settlement_days` (`T+1`) | Drives freshness & market-hours checks. |
| `instruments` | `id (UUID PK)`, `symbol`, `isin (NULLABLE)`, `exchange_code (FK)`, `asset_class` (`equity`/`etf`/`mutual_fund`/`crypto`/`bond`/`sgb`/`cash`), `name`, `currency_code (FK)`, `sector`, `country`, `is_active`, `metadata_json (JSONB)` | Canonical internal key; `UNIQUE(exchange_code, symbol)`. |
| `mutual_fund_schemes` | `instrument_id (UUID PK/FK)`, `amfi_code (UNIQUE)`, `isin_growth`, `isin_idcw`, `amc_name`, `category`, `sub_category`, `plan_type` (`direct`/`regular`), `option_type` (`growth`/`idcw_payout`/`idcw_reinvest`), `expense_ratio NUMERIC(6,4)`, `exit_load_json (JSONB)`, `benchmark_name`, `rta` (`cams`/`kfintech`) | Extends `instruments` for Indian MF specifics. |
| `market_prices` | `instrument_id (UUID PK/FK)`, `price NUMERIC(28,10)`, `prev_close NUMERIC(28,10)`, `currency_code`, `price_date (DATE)`, `price_type` (`eod`/`delayed`/`manual`), `provider_id (FK)`, `fetched_at`, `is_stale (BOOL)` | Fast latest-price lookup table (1 row/instrument). |
| `historical_prices` | `id (BIGSERIAL PK)`, `instrument_id (FK)`, `interval` (`1D`/`1H`), `adjustment` (`raw`/`adjusted`), `provider_id (FK)`, `parquet_path`, `start_date`, `end_date`, `row_count`, `checksum_sha256`, `updated_at` | Catalog index pointing to immutable/versioned Parquet files! |
| `nav_history` | `id (BIGSERIAL PK)`, `instrument_id (FK)`, `nav_date (DATE)`, `nav NUMERIC(20,6)`, `provider_id (FK)`, `fetched_at` | `UNIQUE(instrument_id, nav_date)`; compact (~1–3K rows/scheme/decade), fine directly in Postgres or mirrored to Parquet for backtests. |

### 2.3 Portfolio Accounting & Discovery
| Table | Key Columns | Constraints / Notes |
|---|---|---|
| `cas_imports` | `id (UUID PK)`, `user_id (FK)`, `source_rta` (`cams`/`kfintech`/`nsdl`/`cdsl`/`groww_csv`), `file_sha256 (UNIQUE per user)`, `vault_path`, `statement_from`, `statement_to`, `parser_version`, `status` (`uploaded`/`parsed`/`reviewed`/`committed`/`failed`), `parsed_summary_json (JSONB)`, `created_at` | Idempotent upload via SHA-256 prevents double-importing identical CAS PDFs. |
| `transactions` | `id (UUID PK)`, `user_id (FK)`, `instrument_id (FK NULL for cash)`, `account_label`, `folio_number (masked/encrypted)`, `source_type` (`cas`/`groww_csv`/`broker_sync`/`manual`/`corporate_action`/`adjustment`), `source_ref_id`, `dedup_hash (UNIQUE)`, `txn_type` (`buy`/`sell`/`sip`/`redemption`/`switch_in`/`switch_out`/`dividend`/`idcw_reinvest`/`split`/`bonus`/`deposit`/`withdrawal`/`fee`/`tax`/`transfer_in`/`transfer_out`), `trade_date (DATE)`, `settlement_date (DATE)`, `quantity NUMERIC(28,10)`, `unit_price NUMERIC(28,10)`, `gross_amount NUMERIC(28,10)`, `fees NUMERIC(28,10)`, `taxes NUMERIC(28,10)`, `net_amount NUMERIC(28,10)`, `currency_code (FK)`, `fx_rate_to_base NUMERIC(20,10)`, `is_reversal (BOOL)`, `reverses_txn_id (FK NULL)`, `notes`, `created_at` | **Append-only ledger!** Corrections create reversal + replacement entries, never silent `UPDATE`/`DELETE`. |
| `corporate_actions` | `id (UUID PK)`, `instrument_id (FK)`, `action_type` (`split`/`bonus`/`dividend`/`merger`/`name_change`), `ex_date (DATE)`, `record_date (DATE)`, `ratio_num NUMERIC(20,8)`, `ratio_den NUMERIC(20,8)`, `cash_amount NUMERIC(28,10)`, `applied_flag (BOOL)`, `source_provider_id (FK)` | Drives deterministic lot adjustments. |
| `tax_lots` | `id (UUID PK)`, `user_id (FK)`, `instrument_id (FK)`, `open_txn_id (FK)`, `acquired_date (DATE)`, `original_qty NUMERIC(28,10)`, `remaining_qty NUMERIC(28,10)`, `unit_cost_base NUMERIC(28,10)`, `unit_cost_native NUMERIC(28,10)`, `closed_at (NULLABLE)` | Deterministic FIFO lot tracking for exact Indian STCG/LTCG holding-period classification. |
| `holdings` | `id (UUID PK)`, `user_id (FK)`, `instrument_id (FK)`, `account_label`, `quantity NUMERIC(28,10)`, `avg_cost_native NUMERIC(28,10)`, `avg_cost_base NUMERIC(28,10)`, `market_value_base NUMERIC(28,10)`, `unrealised_pnl_base NUMERIC(28,10)`, `as_of_date (DATE)`, `recomputed_at` | **Materialized projection** fully rebuildable from `transactions` + `market_prices` + `fx_rates`. |
| `portfolio_snapshots` | `id (UUID PK)`, `user_id (FK)`, `snapshot_date (DATE)`, `total_value_base NUMERIC(28,10)`, `invested_base NUMERIC(28,10)`, `cash_base NUMERIC(28,10)`, `unrealised_pnl_base NUMERIC(28,10)`, `realised_pnl_ytd_base NUMERIC(28,10)`, `xirr NUMERIC(12,6)`, `twr_cumulative NUMERIC(12,6)`, `allocation_json (JSONB)`, `data_quality_flag` | `UNIQUE(user_id, snapshot_date)`. Powers historical equity curve & drift tracking. |
| `reconciliation_runs` | `id (UUID PK)`, `user_id (FK)`, `source_type` (`cas`/`broker`), `source_id`, `status` (`matched`/`discrepancy`), `discrepancies_json (JSONB)`, `created_at` | Flags qty, cost-basis, or folio mismatches between external truth & internal ledger. |

### 2.4 AI Research, Agents, Memory & Recommendations
| Table | Key Columns | Constraints / Notes |
|---|---|---|
| `finance_skills` | `id (UUID PK)`, `slug (UNIQUE)`, `name`, `category`, `version`, `markdown_body`, `is_active`, `updated_at` | On-demand methodology modules (English, India-adapted). |
| `research_reports` | `id (UUID PK)`, `user_id (FK)`, `title`, `report_type` (`brief`/`deep_dive`/`portfolio_review`/`backtest`), `query_text`, `markdown_body`, `verification_bundle_json (JSONB)`, `content_sha256`, `data_warnings_json (JSONB)`, `status`, `created_at` | Immutable once finalized; SHA-256 tamper-evident digest. |
| `agent_executions` | `id (UUID PK)`, `report_id (FK NULL)`, `parent_execution_id (FK NULL)`, `agent_id`, `model_name`, `used_llm (BOOL)`, `status`, `prompt_tokens`, `completion_tokens`, `latency_ms`, `input_refs_json (JSONB)`, `output_json (JSONB)`, `reviewer_verdict`, `started_at`, `finished_at` | Full observability for every agent step + LLM cost/latency tuning. |
| `agent_messages` | `id (UUID PK)`, `execution_id (FK)`, `role` (`system`/`user`/`assistant`/`tool`), `evidence_id (NULLABLE)`, `content_redacted`, `created_at` | Strictly redacted before persistence — zero secrets or raw PAN/Aadhaar. |
| `research_memory` | `id (UUID PK)`, `user_id (FK)`, `kind` (`preference`/`rule`/`fact`/`view`/`thesis`), `instrument_id (FK NULL)`, `owner_source` (`user`/`agent`), `slug`, `content`, `evidence_refs_json (JSONB)`, `embedding (VECTOR NULL)`, `is_active`, `updated_at` | Agents **cannot overwrite/delete** `owner_source='user'` rows. Pre-write PII filter enforced. |
| `recommendations` | `id (UUID PK)`, `user_id (FK)`, `report_id (FK)`, `instrument_id (FK NULL)`, `action_type` (`consider_buy`/`consider_add`/`hold`/`consider_trim`/`consider_exit`/`rebalance`/`watch`), `thesis_summary`, `sizing_guidance_json (JSONB)`, `risk_notes`, `reviewer_verdict` (`approve`/`conditional`/`insufficient_evidence`), `valid_until (DATE)`, `user_decision` (`pending`/`accepted`/`dismissed`/`deferred`), `created_at` | **Advisory only!** Never linked to any broker order table (no order table exists). |

### 2.5 Quantitative Risk, Backtesting, Alerts & Audit
| Table | Key Columns | Constraints / Notes |
|---|---|---|
| `backtest_runs` | `id (UUID PK)`, `user_id (FK)`, `name`, `strategy_config_json (JSONB)`, `universe_json (JSONB)`, `cost_profile_json (JSONB)`, `start_date`, `end_date`, `is_oos_split (BOOL)`, `status`, `metrics_json (JSONB)`, `equity_parquet_path`, `trades_parquet_path`, `artifact_sha256`, `created_at` | Completely isolated from live broker connections. |
| `risk_metrics` | `id (UUID PK)`, `user_id (FK)`, `scope_type` (`portfolio`/`backtest`/`instrument`), `scope_id (UUID)`, `as_of_date (DATE)`, `window_days`, `confidence_level NUMERIC(5,4)`, `volatility_ann NUMERIC(12,6)`, `sharpe NUMERIC(12,6)`, `sortino NUMERIC(12,6)`, `max_drawdown NUMERIC(12,6)`, `var_hist NUMERIC(12,6)`, `cvar_hist NUMERIC(12,6)`, `beta NUMERIC(12,6)`, `concentration_hhi NUMERIC(12,6)`, `extra_json (JSONB)` | Loss magnitudes strictly positive (`cvar_hist >= var_hist` invariant). |
| `notifications` | `id (UUID PK)`, `user_id (FK)`, `severity` (`info`/`warning`/`critical`), `category` (`staleness`/`drift`/`reconciliation`/`drawdown`/`brief`/`system`), `title`, `body`, `ref_type`, `ref_id`, `is_read (BOOL)`, `created_at` | Feeds Web/Mobile notification center. |
| `audit_logs` | `id (BIGSERIAL PK)`, `seq (BIGINT UNIQUE)`, `user_id (FK NULL)`, `actor` (`user`/`system`/`agent`/`scheduler`), `event_type`, `resource_type`, `resource_id`, `payload_redacted_json (JSONB)`, `prev_record_hash (CHAR(64))`, `record_hash (CHAR(64))`, `created_at` | Hash-chained append-only table (SQL trigger blocks `UPDATE`/`DELETE` on `audit_logs`). |

---

## 3. Indexing & Retention Strategy

- **Composite Indexes:** `(user_id, trade_date DESC)` on `transactions`; `(user_id, instrument_id)` on `holdings` & `tax_lots`; `(instrument_id, nav_date DESC)` on `nav_history`; `(user_id, created_at DESC)` on `notifications`, `research_reports`, `recommendations`.
- **Append-Only Enforcement:** PostgreSQL `BEFORE UPDATE OR DELETE` trigger rejects mutation on `audit_logs` and non-reversal mutation on committed `transactions`.
- **Retention:** `transactions`, `audit_logs`, `cas_imports`, `portfolio_snapshots` retained indefinitely; verbose `agent_messages` traces configurable retention (default 180 days).
