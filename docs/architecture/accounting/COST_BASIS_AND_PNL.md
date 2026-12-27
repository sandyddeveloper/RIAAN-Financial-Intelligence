# RIAAN Wealth — Cost-Basis, P&L & Portfolio Performance Design

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Disclaimer:** Jurisdiction-specific tax notes below are architectural reference points **ONLY** — **NOT tax or legal advice**. Every rule affecting actual tax filing **must be verified by a qualified Chartered Accountant (CA) / tax professional** before relying on RIAAN for tax estimation.

---

## 1. Tax Cost Basis vs Portfolio Performance Cost Basis

A critical architectural separation: **tax cost basis and portfolio performance cost basis are NOT always identical.**

| Dimension | Portfolio Performance Cost Basis | Tax Cost Basis *(Extensible Hook)* |
|---|---|---|
| **Purpose** | Measure true economic cost of remaining holdings & display average buy price matching broker screens (e.g., Groww). | Compute capital gains (`STCG`/`LTCG`/VDA) and holding periods under applicable tax law. |
| **Common Method in India** | **Weighted Average Cost (WAC)** (matches Groww / NSE broker portfolio UIs). | **FIFO** (First-In, First-Out) for demat shares & mutual funds under Indian Income-tax rules. |
| **Fees & Taxes** | Typically includes brokerage/exchange fees/stamp duty depending on user view (both gross & net tracked). | Jurisdiction-dependent (e.g., STT not deductible for Indian equity capital gains; crypto/VDA `Sec 115BBH` restricts deductions strictly to cost of acquisition). |
| **Bonus Shares** | Total invested unchanged; avg cost diluted across `old + bonus` shares. | **Nil (`₹0`) cost** on bonus lot; holding period begins from bonus **allotment date** (not original buy date). |
| **Pre-1 Feb 2018 Equity** | Actual historical cost paid. | Grandfathering FMV rule (higher of actual cost vs lower of 31 Jan 2018 FMV and sale price). |

**Architectural Decision:** Keep **one immutable ledger** (`transactions` + `transaction_entries`). Store `cost_basis_method` (performance display) and `tax_basis_method` (future tax-lot engine) **separately** on `portfolios` / `asset_categories`. Compute projections independently so changing a display view or updating a tax rule **never mutates historical transactions**.

---

## 2. Comparison of Cost-Basis Methods

| Method | How Disposals Match Lots | Pros | Cons | Best Fit |
|---|---|---|---|---|
| **FIFO** *(First-In, First-Out)* | Oldest open lots consumed first (per account/folio/demat + instrument). | Matches Indian Income-tax statutory rule for demat shares & mutual funds; deterministic; exact holding period per lot. | More state than WAC (requires lot queue); displayed avg cost may differ from broker WAC UI. | **Tax basis (Indian Equities, Indian MFs, Indian ETFs)**; optional performance view. |
| **Weighted Average Cost (WAC)** | Running pool: `avg_cost = total_cost / total_qty`; disposal removes `sold_qty × avg_cost`. | Simple, fast, matches Groww & most Indian brokerage "Avg Price" displays; unaffected by lot ordering ties. | **Not valid** for Indian demat/MF tax capital gains; loses per-lot holding-period dates. | **Performance display default** for equities, MFs, ETFs, crypto (plus optional Canadian/some international tax contexts). |
| **Specific Identification (Spec-ID)** | Disposal explicitly references chosen open lot IDs. | Maximum precision for US equities (if broker confirms specific lot selection) and audit reconciliation. | Requires broker/user lot selection metadata unavailable in basic Indian CSV/CAS statements. | **Optional future mode** for global equities (e.g., US brokers supporting Spec-ID) & multi-wallet crypto audits. |

---

## 3. Recommended Defaults by Asset Class

| Asset Class | Performance Display Default | Tax-Lot Engine Default *(Future Extension)* | Jurisdiction / Tax Caveat Flagged for CA Review |
|---|---|---|---|
| **Indian Equities** | `weighted_average` | `fifo` (per demat account) | *Verify:* `Sec 45(2A)` (Income-tax Act, 1961) → equivalent section in **Income-tax Act, 2025** (effective 1 Apr 2026); pre-1 Feb 2018 grandfathering (`112A`); STT non-deductibility; bonus stripping; buyback taxation rules post-Oct 2024. |
| **Global Equities** | `weighted_average` | `fifo` *(configurable `specific_id`)* | *Verify:* Indian resident taxation of foreign shares (24m LTCG vs STCG slab, indexation removal rules), **SBI TT Buying Rate** rule for FX conversion in Indian ITR (Rule 115), US-India DTAA foreign tax credit for 25% US withholding tax, Schedule FA reporting. |
| **Indian Mutual Funds** | `weighted_average` | `fifo` (per folio + scheme ISIN) | *Verify:* Equity-oriented (`111A` STCG / `112A` LTCG thresholds & rates) vs debt/`Sec 50AA` "specified mutual funds" acquired on/after 1 Apr 2023; MF `SWITCH` = taxable disposal; TDS threshold updates (w.e.f. 1 Apr 2026 under Income-tax Act, 2025 `Sec 393` replacing `194K`); **exit load** treatment. |
| **International Mutual Funds** | `weighted_average` | `fifo` | *Verify:* Classified as unlisted/foreign mutual funds vs domestic feeder funds; tax rates/holding periods for Indian residents; FX rate rule (Rule 115). |
| **ETFs** (Indian & Global) | `weighted_average` | `fifo` | *Verify:* Equity ETF vs Gold/Debt/International ETF classification in India; Liquid ETF daily fractional dividend reinvestment cost basis & tax treatment. |
| **Cryptocurrency (VDA)** | `weighted_average` | `fifo` *(configurable per-wallet vs global pool)* | *Verify:* **High uncertainty — CA confirmation mandatory!** Under Indian VDA rules (`Sec 115BBH`, `194S`, `2(47A)` of 1961 Act + 2025 Act mapping): flat 30% tax + cess, 1% TDS, **no loss set-off**, **no deduction except cost of acquisition** (confirm treatment of trading/exchange/gas fees!), whether FIFO is accepted across wallets vs per-wallet, and crypto-to-crypto swap valuation. |
| **Cash & Equivalents** | Par (`1.000000`) | N/A *(interest taxed as income)* | *Verify:* Interest accrual vs receipt basis; TDS reconciliation. |

> **Versioned Tax Policy Rule:** Tax rates, holding-period thresholds, and fee-deductibility flags will **NEVER** be hardcoded into ledger posting logic. They will live in versioned configuration files (`tax_rules_in_2025.json` / future Task 7 module) clearly stamped `ESTIMATED — CONSULT CA`.

---

## 4. Extensible Tax-Lot Architecture (No Ledger Rewrite)

When tax-lot tracking is activated in a later task:
1. Replay ordered immutable `transactions` + `transaction_entries` + `corporate_actions` per `(portfolio_id, account_id, instrument_id)` using `(trade_date, sequence_no)`.
2. Insert derived rows into the deferred extension tables **`tax_lots`** and **`tax_lot_disposals`** (schema in [`ACCOUNTING_DATABASE_SCHEMA.md`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/docs/architecture/accounting/ACCOUNTING_DATABASE_SCHEMA.md) §3.19).
3. Support `holding_period_start_date` separately from `acquired_date` so **splits** inherit the original purchase date while **bonus allotments** start a fresh holding period on `allotment_date`, and **demergers** inherit original purchase date while splitting cost via `cost_allocation_ratio`.
4. Rebuilding `tax_lots` after a `REVERSAL`, `ADJUSTMENT`, or corporate-action fix is a pure deterministic replay.

---

## 5. Realized vs Unrealized P&L & FX Decomposition

### 5.1 Realized P&L (Strictly Separate from Unrealized)
- **Capital Realized P&L (Native):**
  $$\text{Realized P\&L}_{\text{native}} = \text{Gross Proceeds}_{\text{native}} - \text{Disposed Cost Basis}_{\text{native}} - \text{Deductible Selling Costs}_{\text{native}}$$
- **Capital Realized P&L (Base):**
  $$\text{Realized P\&L}_{\text{base}} = (\text{Net Proceeds}_{\text{native}} \times FX_{\text{sell}}) - \text{Disposed Cost Basis}_{\text{base}}$$
- **Income Return (Shown Separately):** `DIVIDEND` and `INTEREST` gross/net totals are reported in separate fields — never mixed silently into capital gains.

### 5.2 Unrealized P&L (Strictly Separate from Realized)
For any open position where current price $P_t$ and current FX rate $FX_t$ are available:
- **Native Unrealized P&L:**
  $$U_{\text{native}} = (Q \times P_t) - \text{Remaining Cost Basis}_{\text{native}}$$
- **Base Unrealized P&L (Total):**
  $$U_{\text{base}} = (Q \times P_t \times FX_t) - \text{Remaining Cost Basis}_{\text{base}}$$
- **FX Translation Decomposition (Foreign-Currency Positions):**
  - *Asset Return Component (in base):* $U_{\text{asset, base}} = U_{\text{native}} \times FX_t$
  - *FX Translation Component (in base):* $U_{\text{fx, base}} = U_{\text{base}} - U_{\text{asset, base}}$
  - *Check:* $U_{\text{asset, base}} + U_{\text{fx, base}} \equiv U_{\text{base}}$ exactly!
- **If $P_t$ or $FX_t$ is missing:** Set `unrealized_pnl = NULL` and `valuation_status = 'INCOMPLETE'`. **Never substitute `0` or fabricate a price.**

---

## 6. Portfolio Performance Metrics (One Canonical Solver Each)

All metrics use `Decimal` internally (except iterative root-finding tolerance checks bounded to `1e-10` and verified back via exact `Decimal` NPV check!).

### 6.1 XIRR (Extended Internal Rate of Return — Money-Weighted Annualized)
Solves for $r$ such that:
$$\sum_{i=0}^{n} \frac{CF_i}{(1 + r)^{(d_i - d_0)/365}} = 0$$
- **Sign Convention:** External `DEPOSIT` = negative outflow from investor (`-amount`); external `WITHDRAWAL` = positive inflow to investor (`+amount`); final portfolio `total_market_value` on valuation date $d_n$ = terminal positive inflow (`+V_n`).
- **Solver:** Bracketed Newton-Raphson with **Brent/bisection fallback** on `[-0.9999, +100.0]`, verifying `|NPV(r)| < tol` in `Decimal`.
- **Edge Cases:** Return `NULL` (with reason code) if: (a) valuation is `INCOMPLETE`, (b) fewer than 2 cash flows or same-sign flows, (c) holding period < 1 day (avoid nonsensical annualized explosion — optionally report absolute return instead), or (d) multiple/no real roots.

### 6.2 CAGR (Compound Annual Growth Rate)
$$\text{CAGR} = \left(\frac{V_{\text{end}}}{V_{\text{start}}}\right)^{365 / \text{days}} - 1$$
- Appropriate **only** for lump-sum single-instrument or zero-external-cashflow periods. Return `NULL` if `V_start <= 0`, `days < 1`, or interim external cash flows make CAGR misleading (label explicitly as *TWR annualized* when external cash flows exist).

### 6.3 TWR (Time-Weighted Return — Cash-Flow Independent)
Splits history into sub-periods bounded by every external cash-flow date $d_k$ using the **end-of-day external cash-flow convention** (matching daily NSE Bhavcopy / AMFI EOD valuations):
$$R_{\text{TWR}} = \prod_{k=1}^{m} \left(\frac{V_{k,\text{end}} - CF_k}{V_{k,\text{start}}}\right) - 1$$
- **External Cash-Flow Netting (`CF_k`):** Only rows with `is_external_cash_flow = true` enter `CF_k`:
  $$CF_k = \sum (\text{DEPOSIT} + \text{external TRANSFER\_IN}) - \sum (\text{WITHDRAWAL} + \text{external TRANSFER\_OUT})$$
- **Multiple Same-Day Flows:** All external cash flows sharing date $d_k$ are summed into a single net $CF_k$ before computing sub-period return (avoids spurious zero-length sub-periods on EOD data). *For 24/7 crypto with verified intra-day valuations at every flow timestamp, an optional exact timestamp split may be used; otherwise EOD netting is canonical.*
- **First-Day Inflow ($V_{k,\text{start}} = 0$):** Day-0 sub-period return is defined as `0.00000000`, and the chain starts from the closing balance $V_{k,\text{end}}$ of the first funded day (prevents division by zero).
- **Mid-Period Full Withdrawal ($V_{k,\text{end}} = 0$):** Close the active sub-period using $r_k = \frac{0 - CF_k}{V_{k,\text{start}}} - 1$ (where $CF_k < 0$ is the withdrawal outflow), then pause the chain until the next funded day (reusing the verified concept from Task 1 Vibe-Trading research `journal_returns.py`).
- Best metric for comparing portfolio skill against benchmarks (e.g., NIFTY 50 TRI, S&P 500) independent of SIP timing.

### 6.4 MWR (Money-Weighted Return)
- Reported as **cumulative** simple/Modified Dietz return for short periods (< 1 year) and **annualized XIRR** for ≥ 1 year. Explicitly labeled so desktop/mobile clients never confuse MWR with TWR.

---

## 7. Items Explicitly Requiring Qualified Tax Professional (CA) Confirmation

1. Exact section-by-section transition mapping from **Income-tax Act, 1961** to **Income-tax Act, 2025** (effective April 1, 2026) for capital gains, bonus stripping, grandfathering, and TDS.
2. Deductibility of crypto exchange trading fees, GST, and blockchain gas fees under VDA (`Sec 115BBH` / 2025 Act equivalent).
3. Acceptable lot-matching basis (global FIFO vs per-wallet FIFO) for multi-wallet/multi-exchange cryptocurrency holdings in India.
4. Classification and holding-period treatment of international/offshore mutual funds held by Indian residents.
5. Exact FX conversion rate source (e.g., SBI TT Buying Rate under Rule 115 vs RBI/FBIL reference rate) for ITR filing of global equity sales & dividends.
6. Bonus stripping (`Sec 94(8)` / 2025 Act equivalent) detection window and impact on loss disallowance.
