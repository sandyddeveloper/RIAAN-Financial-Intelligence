# RIAAN Wealth — Market Valuation Design

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Core Rule:** **Never fabricate missing market prices.** Every valuation explicitly declares its price source, timestamp, currency, freshness status, and completeness state.

---

## 1. Price & Data Sources by Asset Class (Zero-Cost Priority)

Aligned with `data_providers` (already seeded in Task 2 migration `0001_initial_foundation.py`) and Task 1 `RIAAN_DATA_SOURCE_MATRIX.md`:

| Asset Class | Primary Source | Fallback Source | Price Type | Typical Update Frequency | Timezone / Session |
|---|---|---|---|---|---|
| **Indian Equities** | `nse_bhavcopy` (official EOD) | `yfinance` (`.NS`/`.BO`) → `manual` | `EOD_CLOSE` | Once daily post-market (~18:30–19:30 IST) | `Asia/Kolkata` (09:15–15:30 IST, Mon–Fri excl. NSE holidays) |
| **Indian Mutual Funds** | `amfi_nav` (official `NAVAll.txt`) | `mfapi` → `cas_*` statement NAV → `manual` | `NAV` | Once daily (~21:00–23:30 IST, T-day for domestic, T-1 for international feeder funds) | `Asia/Kolkata` |
| **International Mutual Funds** | Public NAV feed (if verified available in Task 4) | `manual` statement import | `NAV` / `MANUAL` | Daily or monthly (fund-dependent) | Fund domicile TZ |
| **Global Equities** | `yfinance` (unauthenticated, unofficial) | `manual` | `EOD_CLOSE` / `DELAYED` | Daily post-close (04:00 EST / ~02:30 IST next day) | `America/New_York` (or listing exchange TZ) |
| **ETFs (Indian / Global)** | Exchange EOD (`nse_bhavcopy` / `yfinance`) | `manual` | `EOD_CLOSE` | Daily post-market | Exchange TZ |
| **Cryptocurrency** | `ccxt_public` (public ticker endpoints) | `manual` | `SPOT` | On-demand / periodic | **`UTC` (24/7 — no weekends/holidays!)** |
| **Cash & Equivalents** | Par (`1.000000` native) | N/A | `par_value` | Always current in native currency (FX-converted if foreign) | N/A |
| **FX Rates** | `rbi_dbie` / FBIL reference (INR pairs) + `fred` | `yfinance` (`USDINR=X`) → `manual` | `REFERENCE_EOD` | Daily (business days) | `Asia/Kolkata` / `UTC` |

> **Adjustment Rule:** Portfolio valuation on historical date `D` **MUST** use `price_history.is_adjusted = false` (raw unadjusted price/NAV as of date `D`) matching the unadjusted ledger quantity on date `D`. Adjusted prices (`is_adjusted = true`) are forbidden in portfolio valuation!

---

## 2. Valuation Resolution Algorithm (Deterministic & Transparent)

For any `(portfolio_id, account_id, instrument_id)` on target `valuation_date = D`:

1. **Par Cash Shortcut:** If `valuation_basis = 'par_value'`, price = `Decimal("1.0000000000")`, freshness = `FRESH`.
2. **Exact-Date Lookup:** Query `price_history` where `instrument_id = X`, `is_adjusted = false`, `price_date = D`, ordered by provider priority (e.g., official exchange/AMFI > unofficial `yfinance` > `manual`).
3. **Prior-Trading-Day Fallback (Bounded):** If no row exists on `D` (e.g., weekend, NSE holiday, or before today's EOD publish), look back for the most recent row with `price_date < D` **within `max_lookback_days`** (configurable; default `7` calendar days for equities/MFs/ETFs, `1` day for crypto, `35` days for monthly-reported offshore MFs with explicit `STALE` warning!).
4. **Never Forward-Fill Silently:**
   - If a prior price is used **only** because `D` is a holiday/weekend or before today's EOD close → freshness is `FRESH` or `DELAYED` (with `market_session_note = 'weekend_last_close'`).
   - If the price age exceeds the asset class's stale threshold → mark `freshness_status = 'STALE'` and `valuation_status = 'ESTIMATED'`.
   - If **no** price exists within `max_lookback_days` → set `market_price_native = NULL`, `market_value_native = NULL`, `market_value_base = NULL`, `unrealized_pnl_* = NULL`, `freshness_status = 'MISSING'`, `valuation_status = 'INCOMPLETE'`. **Never substitute `0` or purchase cost as market price silently!**
5. **FX Conversion (When `native_currency != base_currency`):**
   - Look up `currency_exchange_rates` for `(native_currency, base_currency)` on `D` (bounded lookback ≤ 7 days).
   - If direct pair missing, check inverse pair `(base_currency, native_currency)` and compute `1 / rate` (`rate_type = 'INVERSE_DERIVED'`, quantized to 10 dp).
   - If FX rate missing → `market_value_base = NULL`, increment `missing_fx_count`, `valuation_status = 'INCOMPLETE'`.
   - **Stablecoin Caveat (`USDT`, `USDC`):** Never assume `1 USDT = 1.00 USD`. Look up explicit `USDT→USD` or `USDT→INR` spot rate; if missing, flag `INCOMPLETE`.

---

## 3. Staleness Thresholds by Asset Class

| Asset Class | `FRESH` | `DELAYED` | `STALE` | `MISSING` (Beyond Max Lookback) |
|---|---|---|---|---|
| **Indian Equities / ETFs** | Latest trading session close (≤ 1 trading day) | Intraday/previous session (1–2 trading days) | > 2 trading days | > 7 calendar days (or zero price rows) |
| **Global Equities / ETFs** | Latest exchange session close (≤ 1 trading day) | 1–2 trading days | > 2 trading days | > 7 calendar days |
| **Indian Mutual Funds** | Latest business day NAV (≤ 1 business day; T-1 for feeder funds) | 2 business days | > 2 business days | > 10 calendar days |
| **International Mutual Funds** | ≤ 3 business days | 4–7 business days | > 7 business days | > 35 calendar days |
| **Cryptocurrency (24/7 UTC)** | ≤ 1 hour (live view) / ≤ 24 hours (daily snapshot) | 1–6 hours (live) | > 6 hours (live) / > 24 hours (daily) | > 48 hours |
| **FX Rates** | ≤ 1 business day | 2–3 business days | > 3 business days | > 7 calendar days |
| **Cash & Equivalents** | Always `FRESH` (native par) | — | — | Only if foreign FX rate missing |

*(Thresholds stored in `asset_categories.default_stale_hours` / `system_config` — configurable without code changes.)*

---

## 4. Portfolio Completeness Semantics

When aggregating holdings into `portfolio_valuations`:

| Condition Across Open Positions (`qty > 0`) | `portfolio_valuations.completeness_status` | `total_market_value` Behavior | `xirr` / `twr` Behavior |
|---|---|---|---|
| All positions `FRESH` or `DELAYED`, all FX rates present | **`COMPLETE`** | Exact sum (`valued_market_value + cash_value`). | Computed normally. |
| Zero `MISSING` prices/FX, ≥ 1 position `STALE` (or `MANUAL` older than threshold) | **`ESTIMATED`** | Sum computed and returned with explicit `stale_price_count > 0` + structured `warnings_json`. | Computed with `data_quality = 'ESTIMATED'` flag. |
| ≥ 1 open position has `MISSING` price or `MISSING` FX | **`INCOMPLETE`** | `total_market_value = NULL` *(to prevent silently understating wealth!)*; **`valued_market_value`** still exposes the partial sum of known positions clearly labeled! | `NULL` (refuses to report misleading return on missing positions). |

> **AI Consumer Safety Contract:** Future RIAAN Research / Specialist Agents (Tasks 5–6) receive `completeness_status`, `stale_price_count`, `missing_price_count`, `price_timestamp`, `provider_code`, and `warnings_json` on every read DTO. The Independent Reviewer agent will explicitly reject conclusions built on `INCOMPLETE` or unacknowledged `STALE` valuations.

---

## 5. Required Valuation Attribution Payload (API Contract Preview)

Every valued position returned by Task 3.2+ APIs includes:
```json
{
  "instrument_id": "...",
  "symbol": "INFY",
  "quantity": "10.000000000000",
  "market_price_native": "1850.5000000000",
  "native_currency": "INR",
  "fx_rate_used": "1.0000000000",
  "market_value_base": "18505.000000",
  "base_currency": "INR",
  "price_source": "nse_bhavcopy",
  "price_type": "EOD_CLOSE",
  "price_timestamp": "2026-12-24T10:00:00Z",
  "is_adjusted": false,
  "freshness_status": "FRESH",
  "valuation_status": "COMPLETE",
  "warnings": []
}
```
*(All numeric strings serialized from `Decimal` — never raw JSON floats.)*
