# RIAAN Wealth — Financial Data Source Feasibility Matrix

> **Monthly API Budget:** **₹0 / month** (strictly zero-cost initial posture)
> **Primary Broker:** **Groww**
> **Mutual Fund Holdings Status:** Currently unknown — architecture **must discover** all folios via CAMS/KFintech Consolidated Account Statement (CAS) import.
> **Verification Date:** 2026-12-27 (UTC). All external pricing, regulatory, and API claims cite verified sources found during inspection.

---

## 1. Classification Legend

- **Free** — Official, documented, ₹0 ongoing cost.
- **Free trial** — Limited ₹0 tier with feature restrictions.
- **Paid** — Subscription required for full capability.
- **Manual import** — Zero-cost user-initiated download/upload (PDF/CSV/Excel).
- **Unofficial** — Community library calling undocumented/public web endpoints; may break or throttle.
- **Restricted** — Requires regulatory licensing, institutional approval, or closed API.
- **Unknown** — Terms/pricing could not be conclusively verified.

---

## 2. Indian Market Data Sources

| Provider | Classification | Supported Data | Auth | Rate Limits & Restrictions | Historical Coverage | Update Frequency | Data Quality & Reliability | Fallback Provider |
|---|---|---|---|---|---|---|---|---|
| **Groww Trade API — Free Trial** | **Free trial** | Portfolio holdings, positions, orders (read endpoints). *Excludes live data & backtesting APIs* per Groww's Sept 2026 blog (`groww.in/blog/api-trading-on-groww`). | API key + daily 2FA login + SEBI static IP framework (effective 1 Apr 2026, per Marketcalls May 2025/2026 update). | Free trial excludes live market feeds & backtesting historical API. **Verify exact Free Trial duration & read-only scoping** before relying on it permanently. | Limited / none on free tier for market history | On-demand (daily token) | **High** for holdings (when active), **Medium** reliability due to daily 2FA & static IP friction. | **Groww CSV/Excel holdings & contract note import** (₹0 permanent). |
| **Groww Trade API — Paid** | **Paid** *(excluded for ₹0 budget)* | Live data, historical OHLC, portfolio, positions, orders. | Same as above | ₹499/mo + 18% GST (or ₹4,999/yr + 18% GST). Verified on `915.groww.in/pricing` & `groww.in/blog/api-trading-on-groww`. | Multi-year historical candles | Real-time / EOD | High | Not used initially (exceeds ₹0 budget). |
| **Groww Web Exports (CSV/XLSX/PDF)** | **Manual import** | Equity/ETF tradebook, holdings snapshot, P&L statement, contract notes. | None (user downloads from Groww app/web) | Zero API limit; periodic manual effort. | Full account history | User-triggered (weekly/monthly) | **High** (authoritative broker export) | None needed (ground truth alongside CDSL CAS). |
| **AMFI `NAVAll.txt` / `NAVOpen.txt`** | **Free** | Official daily NAV, scheme code, ISIN (Growth/IDCW), AMC, category for all Indian MFs (`amfiindia.com/spages/navall.txt`). | None | Fair-use; cache daily! Occasional URL/outage blips reported (e.g., Sept 2025 Reddit report). | Latest daily snapshot only (separate web form for history) | Daily (~21:00–23:30 IST on business days) | **Authoritative** official industry source; **High** quality. | `api.mfapi.in` |
| **MFAPI (`api.mfapi.in`)** | **Free** / *Community-run (verify SLA)* | Search schemes, latest NAV, full historical daily NAV JSON (`GET /mf/{scheme_code}`). Verified via `mfapi.in/docs/`. | None | Fair-use rate limiting enforced; recommends caching. | Full historical NAV per scheme | Daily | **Good** (mirrors AMFI); single community host introduces availability risk. | Local Parquet archive + AMFI NAV History manual download. |
| **NSE / BSE Bhavcopy & Archives** | **Free** *(public EOD files)* | Official daily OHLC, volume, delivery %, ISIN, series, index history (`nseindia.com`, `bseindia.com`, `niftyindices.com`). | None (browser-like session headers/cookies sometimes required for JSON endpoints; CSV archives free). | Aggressive scraping gets IP-blocked; **strictly 1.5s+ polite delay**, fetch once daily EOD only. Commercial redistribution requires paid NSE/BSE subscription (`nseindia.in/static/market-data/eod-historical-data-subscription`). | Deep multi-year EOD archives (URL formats changed in 2024 — verify active UDiFF Bhavcopy path in Task 4). | Daily EOD (~18:00–20:00 IST) | **Authoritative** for prices & delivery; **Medium** scraping stability when exchange updates site layout. | `yfinance` (`.NS` / `.BO`) |
| **NSE / BSE Unofficial JSON Scrapers** | **Unofficial** | Live/delayed quotes, corporate actions, shareholding, filings. | Session cookies | Unofficial; prone to HTTP 403/Akamai blocks and layout breaks. | Limited | On-demand | Low–Medium | Official EOD CSV + manual PDF filings + `yfinance`. |
| **CAMS / KFintech CAS PDF (Mailback)** | **Manual import** *(₹0 official!)* | **Complete cross-AMC mutual fund holdings & full transaction history** (SIPs, purchases, redemptions, switches, IDCW, folios, ISINs). Verified via `camsonline.com` & `mfs.kfintech.com`. | User PAN + registered email + self-chosen PDF password. | Zero API cost; delivered via email as password-protected PDF. Parse **100% locally** using open-source MIT-licensed `casparser` (`github.com/codereverser/casparser`). | Decades (since folio inception!) | User-triggered (monthly / quarterly) | **Authoritative** RTA record; PDF parser needs regression fixtures for occasional layout shifts. | NSDL/CDSL combined demat+MF CAS PDF. |
| **NSDL / CDSL Consolidated Account Statement (CAS)** | **Manual import** | Unified monthly view of Demat equities, ETFs, bonds, SGBs, **and** demat-held MF units across brokers. | User PAN + PDF password | Free monthly email from depository. | Monthly snapshot + recent month txns | Monthly | **Authoritative** depository record. | Groww holdings CSV. |
| **MFCentral** | **Manual import** (Portal) / **Restricted** (API) | Official CAMS+KFintech investor services portal (`mfcentral.com`). *Note:* Commercial vendor `casparser.in` claimed in Oct 2025 that MFCentral's third-party **data API** was shut down in Sept 2025, while AMFI SID PDFs from March–Nov 2026 confirm MFCentral remains active as an **Official Point of Acceptance / investor portal**. **Verify API status directly if ever sought.** | OTP / PAN login on portal | No public free developer API for personal local apps. | Portal CAS request | On-demand | High (manual portal) | Direct CAMS/KFintech mailback CAS PDF. |
| **Account Aggregator (Sahamati AA)** | **Restricted** / **Paid** | Consent-based electronic fetch of bank, demat, MF, NPS, insurance. | Must be RBI/SEBI/IRDAI/PFRDA-regulated FIU + Sahamati certification. | Per industry reporting (`casparser.in` Oct 2026), Sahamati standard rate card started 1 Dec 2026 (up to ₹96/account for 20Y history + high compliance cost ₹5–25L). | Capped at 2Y per fetch (CT004 template) | On consent | High (regulated) | **Not feasible** for ₹0 personal app; use CAS PDFs. |
| **Commercial CASParser SaaS (`casparser.in`)** | **Free trial** / **Paid** | Cloud API for CAMS/KFintech/CDSL/NSDL PDFs & Gmail sync. | API key | 10 free credits/mo, paid from ₹999/mo. **Not recommended** for privacy-first local RIAAN because PDFs leave your machine! Use the **open-source local Python library** `casparser` instead. | Full | On-demand | High | Open-source local `casparser` + `pypdf` / `pdfplumber`. |
| **Official Company Disclosures (BSE/NSE Filings)** | **Free** *(public)* | Annual reports, quarterly results, investor presentations, corporate action announcements. | None | Manual download or polite rate-limited fetch; store locally in `/data/vault/`. | Multi-year | Quarterly / Event | **Authoritative** | None |
| **RBI DBIE / FBIL Reference Rates** | **Free** | Repo rate, India CPI, GDP, G-Sec yields, FX reserves, FBIL USD/INR reference rate (`data.rbi.org.in`, `rbi.org.in`). | None | No clean REST JSON API for all series; CSV/Excel downloads or periodic sync. | Decades | Daily (FX), Weekly (Reserves/Repo), Monthly (CPI) | **Authoritative** | FRED (`RBINBIS`, `DEXINUS`, etc.) |

---

## 3. Global, ETF, Crypto & Macro Data Sources

| Provider | Classification | Supported Data | Auth | Rate Limits & Restrictions | Historical Coverage | Update Frequency | Data Quality & Reliability | Fallback Provider |
|---|---|---|---|---|---|---|---|---|
| **`yfinance` (Yahoo Finance)** | **Unofficial** *(Free for personal research)* | Global equities (US/EU/Asia), ETFs, Indian equities (`.NS`/`.BO`), indices (`^NSEI`, `^GSPC`, `^INDIAVIX`), FX (`INR=X`), basic fundamentals, dividends, splits. | None | Undocumented endpoints; unpublished rate limits (HTTP 429 bursts noted in 2024–2025 issues). Apache 2.0 covers library code, **not** Yahoo data; commercial redistribution barred by Yahoo ToS. Personal local research only! | 10–30+ years daily bars | Daily / 15-min delayed | **Good** for US/global daily OHLC; **Occasional gaps/bad splits** on `.NS`/`.BO` fundamentals & adjusted closes. | NSE/BSE Bhavcopy (for India), FRED (for FX), CSV import. |
| **FRED (St. Louis Fed)** | **Free** *(with free API key)* | US Fed funds, CPI, Treasury yields, unemployment, S&P/global macro series, selected India series (`RBINBIS`, exchange rates). | Free API key (`api_key`) | Generous (120 req/min typical — verify current limit at key signup). | Decades | Daily / Monthly / Quarterly | **Authoritative** | Manual CSV from FRED website / RBI DBIE. |
| **CCXT (Public Exchange Endpoints)** | **Free** *(MIT library; exchange public REST)* | Crypto spot tickers, OHLCV candles, trading pairs across major exchanges (e.g., Binance, Kraken, Coinbase public markets). No API key needed for public market data (`docs.ccxt.com`). | None (public endpoints only!) | Per-exchange IP rate limits (~1–2 req/s safe default via `exchange.rateLimit`). **Geo-restrictions** may apply to certain exchanges from India — verify reachable venues at Task 4. | Years of 1D/1H OHLCV depending on exchange | Near real-time / Daily | **High** (direct exchange feeds); verify INR vs USDT quote basis carefully! | Secondary exchange via CCXT (`kraken` / `coinbase` / `coingecko` free tier) + manual CSV. |
| **International Mutual Funds** | **Unofficial / Limited** | US mutual funds often exist in `yfinance` by ticker (e.g., `VFIAX`); non-US/offshore funds often sparse or delayed. | None | Same `yfinance` restrictions. | Variable | Daily | **Low–Medium** (often stale or missing expense ratios / holdings). | Manual CSV / quarterly statement import. |
| **Exchange CSV / Local Seed Import** | **Manual import** | Fallback for any unsupported international MF, SGB, EPF/PPF/FD, or unlisted asset. | None | Zero limits | Full | User-triggered | Authoritative (user-entered) | N/A |

---

## 4. Recommended Zero-Cost (₹0/mo) Ingestion Strategy

| Asset Class | Primary Source | Secondary / Fallback | Personal Holdings Discovery |
|---|---|---|---|
| **Indian Mutual Funds** | AMFI `NAVAll.txt` (daily) + `api.mfapi.in` (history) | Local Parquet archive + AMFI web CSV | **CAMS/KFintech CAS PDF** parsed locally via open-source `casparser` |
| **Indian Equities & ETFs** | NSE/BSE EOD Bhavcopy (daily) | `yfinance` (`.NS`/`.BO`) | Groww CSV/contract note export + NSDL/CDSL CAS + optional Groww Free-Trial read-only check |
| **Global Equities & ETFs** | `yfinance` | Manual CSV / official exchange public EOD | Broker CSV/PDF statement upload |
| **Cryptocurrency** | CCXT public endpoints (read-only, zero keys) | Second CCXT exchange public endpoint | Exchange trade history CSV import (zero private exchange API keys!) |
| **FX Rates (USD/INR, etc.)** | FBIL/RBI Reference Rate / FRED | `yfinance` (`INR=X`) | Recorded FX rate on actual contract note overrides market rate |
| **Macro Indicators** | FRED API (free key) + RBI DBIE | Manual monthly CSV refresh | N/A |
| **Fundamentals & Filings** | Official BSE/NSE PDF disclosures + `yfinance` snapshot | Manual PDF upload to `/data/vault/` | N/A |

---

## 5. Key Risks & Unresolved Verification Items

1. **Groww Free Trial Terms:** Verify whether Groww's ₹0 Free Trial plan is time-limited or perpetually free for portfolio-only reads, and whether SEBI's 1 April 2026 static-IP rule blocks home dynamic-IP broadband connections for read-only endpoints. **Architecture mitigation:** Never depend on live Groww API; Groww CSV/contract note + CDSL CAS always work at ₹0.
2. **MFAPI Availability:** `api.mfapi.in` is a free community service with no SLA. **Mitigation:** Cache full history locally in Parquet immediately on first fetch and update incrementally from official AMFI `NAVAll.txt`.
3. **NSE Bhavcopy URL Drift:** NSE changed Bhavcopy URLs/formats (UDiFF) in 2024; exact live URL patterns must be smoke-tested during Task 4.
4. **CAMS/KFintech PDF Format Drift:** RTA PDF layout tweaks occasionally break regex parsers. **Mitigation:** Keep raw encrypted PDFs in `/data/vault/`, record parser version & checksum, and provide a manual review/correction UI before committing parsed transactions to the ledger.
5. **Crypto Exchange Reachability in India:** Some global crypto exchanges restrict IPs/URLs from India; verify public endpoint connectivity (e.g., Kraken, Coinbase, Binance) during Task 4.
