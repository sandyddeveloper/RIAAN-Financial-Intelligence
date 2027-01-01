# RIAAN Wealth — AI Agent Architecture (`RIAAN Core` & `RIAAN Research`)

> **Design Goal:** High-accuracy, evidence-grounded, zero-hallucination investment intelligence with **pluggable LLM providers** — **local Ollama models** as the zero-egress privacy default, plus optional **BYOK cloud/custom providers** (Google Gemini, Anthropic Claude, and OpenAI-compatible endpoints) — and **strictly zero execution authority**.

---

## 1. Core Orchestration Principles

1. **Deterministic-First Execution:** Before ANY LLM call runs, deterministic Python services fetch market data, compute technical indicators, financial ratios, portfolio XIRR/drift/exposure, VaR/CVaR, and reconciliation checks. LLMs *interpret* structured evidence — they never calculate authoritative metrics or fabricate missing values.
2. **Avoid Unnecessary LLM Calls:** Not every agent needs its own LLM inference. Routine data screening, indicator computation, allocation math, and backtest metrics execute as **pure Python steps** (`needs_llm = False` by default), reserving scarce local LLM compute for synthesis, nuance, contradiction detection, and recommendation narratives.
3. **Serialized Local LLM Queue:** Even when a research DAG has independent branches, **data fetches run concurrently** (I/O bound) while **LLM calls run sequentially** (`llm_semaphore = 1`) through the Ollama client to avoid KV-cache eviction and latency spikes on local hardware.
4. **Evidence-ID Provenance Binding:** Every tool output receives an immutable ID (`[E1]`, `[E2]`, …) stored in `agent_executions` / PostgreSQL JSONB. Agent claims citing a number must reference `{E<n>:field.path}` so deterministic post-validators can reject fabricated or stale figures before the user sees them.
5. **Bounded Context & On-Demand Skills:** Instead of stuffing 80+ finance methodologies into prompts, each agent loads only its 1–2 relevant `SKILL.md` excerpts (typically ≤ 800 tokens) and receives compact JSON summaries (≤ 1,500 tokens per upstream handoff).

---

## 2. Orchestration Flow Diagram

```mermaid
flowchart TD
    Q["User Query / Scheduled Brief"] --> CI_PLAN["1. Chief Investment Intelligence Agent<br/>(Deterministic intent router + optional LLM planner)"]
    CI_PLAN --> DATA["2. Parallel Deterministic Data & Quant Phase<br/>(NO LLM — DB, Parquet, AMFI, NSE, yfinance, CCXT, Accounting)"]
    DATA --> GATE{"Data Freshness &<br/>Completeness Check"}
    GATE -->|Stale / Missing| FLAG["Tag Explicit Data Warnings"]
    GATE -->|OK| DISPATCH["3. Specialist Agent DAG<br/>(TopologicalSorter; LLM queue = 1)"]
    FLAG --> DISPATCH

    subgraph Specialists["Specialist Agents (Activated Only If Relevant)"]
        IN_EQ["Indian Stock Analyst"]
        GL_EQ["Global Equity Analyst"]
        MF["Mutual Fund Analyst"]
        ETF["ETF Analyst"]
        CR["Cryptocurrency Analyst"]
        TECH["Technical Analyst (Determ. + Opt. LLM)"]
        FUND["Fundamental Analyst"]
        QUANT["Quant Research Agent (Determ. + Opt. LLM)"]
        RISK["Portfolio Risk Manager (Determ. + Opt. LLM)"]
        MACRO["Macro Research Agent"]
    end

    DISPATCH --> Specialists
    Specialists --> SYNTH["4. Chief Investment Intelligence Synthesis<br/>(Builds draft recommendation + citations)"]
    SYNTH --> REV["5. Independent Reviewer<br/>(Mandatory audit: staleness, bias, missing risks, evidence check)"]
    REV -->|Reject / Flag Gaps| REVISE["Append Disagreements, Downgrade Confidence,<br/>or Loop Once (max_revisions = 1)"]
    REV -->|Approve / Conditional| FINAL["6. Structured Recommendation Output<br/>(Pydantic schema + SHA-256 hash + DB audit)"]
    REVISE --> FINAL
```

---

## 3. Specification of All 12 Agents

| # | Agent | Independent LLM Call? | Primary Responsibility |
|---|---|---|---|
| 1 | **Chief Investment Intelligence Agent** | **Yes** (synthesis; routing is deterministic-first) | Decomposes query into a minimal DAG, assigns budgets, merges specialist views, drafts final recommendation with confidence level & action options. |
| 2 | **Indian Stock Analyst** | **Conditional** (Yes for thesis/qualitative; No for simple quote/screen) | NSE/BSE equity context: sector positioning, promoter/institutional trends, Indian corporate disclosures, regulatory/SEBI events. |
| 3 | **Global Equity Analyst** | **Conditional** | US/international equities, currency (USD/INR) impact on INR-denominated returns, earnings & competitive moat synthesis. |
| 4 | **Mutual Fund Analyst** | **Conditional** | Direct vs Regular plan comparison, TER drag, category benchmark alpha, rolling returns, SIP consistency, fund overlap, exit-load awareness. |
| 5 | **ETF Analyst** | **No (default)** / Conditional | Tracking difference/error, AUM/liquidity, bid-ask spread proxy, expense ratio, Indian vs international ETF taxation. |
| 6 | **Cryptocurrency Analyst** | **Conditional** | Spot crypto regime, volatility/drawdown context, correlation to equities, custody/regulatory risk (30% Indian VDA tax note, 1% TDS awareness). |
| 7 | **Technical Analyst** | **No (default)** / Conditional | Deterministic indicators (SMA/EMA, RSI, MACD, ATR, Bollinger, 52W levels, volume trends); LLM invoked only if narrative synthesis is requested. |
| 8 | **Fundamental Analyst** | **Conditional** | Ratios (P/E, P/B, ROE, ROCE, D/E, FCF yield, margins), growth trends, valuation sanity vs historical range (no invented forecasts). |
| 9 | **Quantitative Research Agent** | **No (default)** / Conditional | Runs backtest plans, walk-forward/OOS checks, Monte Carlo, factor exposure, bootstrap Sharpe CIs; LLM only explains trade-offs. |
| 10 | **Portfolio Risk Manager** | **Conditional** (metrics deterministic; narrative optional) | Concentration (single stock/sector/AMC/asset class), VaR/CVaR, drawdown, currency exposure, correlation matrix, position-sizing caps, diversification gaps. |
| 11 | **Macro Research Agent** | **Conditional** | RBI repo rate, India CPI, 10Y G-Sec yield, USD/INR, US Fed funds, crude oil, VIX/India VIX — maps macro regime to asset-class implications. |
| 12 | **Independent Reviewer** | **Yes (mandatory for recommendations)** | Adversarial auditor: challenges confirmation bias, verifies every number matches `[E<n>]`, flags stale data/survivorship/look-ahead bias, checks risk limits, issues verdict (`approve` / `conditional` / `insufficient_evidence`). |

---

## 4. Detailed Agent Contracts

### 4.1 Common Envelope (Every Agent Execution)
- **Inputs:** `execution_id`, `parent_run_id`, `user_query`, `as_of_timestamp`, `evidence_refs: list[str]`, `portfolio_snapshot_id | None`, `token_budget`, `skill_excerpts: list[str]`.
- **Available Tools:** Strict allowlist subset of the read-only `ToolRegistry` per agent (never global access).
- **Output Schema (Pydantic v2):**
  ```json
  {
    "agent_id": "string",
    "status": "completed | degraded | skipped | failed",
    "summary": "string (concise, max 400 words)",
    "key_findings": [
      {
        "claim": "string",
        "evidence_refs": ["E1", "E3"],
        "confidence": "high | medium | low",
        "is_fact_or_opinion": "fact | inference | opinion"
      }
    ],
    "data_warnings": ["string (stale price, missing fundamental, etc.)"],
    "risks": ["string"],
    "metrics": {},
    "errors": []
  }
  ```
- **Failure Handling:** Per-agent timeout (`60–180s` configurable for local CPU LLM). On JSON parse failure → 1 constrained retry with grammar/JSON-schema enforcement (`format` param in Ollama). On second failure → mark `degraded`, preserve deterministic metrics, NEVER fabricate prose.
- **Validation Requirements:** Post-validator checks: (a) Pydantic schema validity, (b) every referenced `E<n>` exists in run evidence ledger, (c) numeric tolerance check (cited numbers match source field within rounding epsilon), (d) no forbidden execution language claiming an order was placed.

### 4.2 Agent-Specific Inputs, Data Sources, Tools & Dependencies

| Agent | Required Inputs | Data Sources | Read-Only Tools Allowed | Dependencies |
|---|---|---|---|---|
| **Chief Investment Intelligence** | Query, intent, optional portfolio snapshot | All upstream outputs | `get_portfolio_summary`, `search_memory`, `get_run_evidence` | Runs at start (plan) & end (synthesis) |
| **Indian Stock Analyst** | NSE/BSE ticker(s), timeframe | Bhavcopy/Parquet, yfinance `.NS`/`.BO`, company filings/disclosures | `get_market_data`, `get_fundamentals`, `get_corporate_actions`, `get_filings`, `get_portfolio_holdings` | None (parallel data phase) |
| **Global Equity Analyst** | Global ticker(s), USD/INR FX | yfinance, FRED FX | `get_market_data`, `get_fundamentals`, `get_fx_rate`, `get_portfolio_holdings` | FX rate fetched first |
| **Mutual Fund Analyst** | AMFI scheme code(s) / ISIN / CAS folios | AMFI `NAVAll.txt`, MFAPI, CAS ledger | `get_mf_nav_history`, `get_mf_metadata`, `get_mf_holdings_summary`, `calc_sip_xirr`, `calc_fund_overlap` | Accounting engine (for user's folios) |
| **ETF Analyst** | ETF ticker(s), benchmark index | Bhavcopy/yfinance, benchmark indices | `get_market_data`, `get_etf_metrics`, `calc_tracking_error` | Benchmark series loaded |
| **Crypto Analyst** | Trading pair(s) (e.g., `BTC/USDT`) | CCXT public REST, USD/INR FX | `get_crypto_ohlcv`, `get_fx_rate`, `calc_risk_metrics`, `get_portfolio_holdings` | FX rate loaded |
| **Technical Analyst** | Instrument OHLCV / NAV series | Parquet cache | `calc_technical_indicators`, `get_market_data` | Market price series |
| **Fundamental Analyst** | Financial statements / ratios | yfinance info, manually imported / official filings | `get_fundamentals`, `calc_valuation_ratios`, `search_filings` | Instrument identity resolution |
| **Quant Research Agent** | Strategy spec, universe, date range | Parquet historical store | `run_backtest`, `run_walk_forward`, `run_monte_carlo`, `calc_factor_stats` | Market history + cost config |
| **Portfolio Risk Manager** | Portfolio snapshot + proposed action | Accounting DB + Parquet history | `get_portfolio_snapshot`, `calc_var_cvar`, `calc_correlation_matrix`, `calc_concentration`, `calc_hrp_weights` | Accounting + price history |
| **Macro Research Agent** | Region (`IN`, `US`, `GLOBAL`), horizon | RBI/DBIE manual/feed, FRED, FX, crude/gold proxies | `get_macro_series`, `get_fx_rate`, `get_index_snapshot` | None |
| **Independent Reviewer** | Draft synthesis + full evidence ledger + risk output | Evidence ledger only (no unverified web speculation) | `read_evidence`, `check_data_freshness`, `verify_numeric_claims`, `check_risk_limits` | All active specialists + Risk Manager + Draft Synthesis |

---

## 5. Independent Reviewer Guardrails (Mandatory Checklist)

Every recommendation surfaced to the user must pass the Independent Reviewer's hybrid audit (**deterministic checks first, LLM critique second**):

1. **Data Freshness Gate (Deterministic):**
   - Indian equity price > 3 trading days old → flag `STALE_EQUITY_DATA`.
   - Mutual fund NAV > 3 business days old → flag `STALE_NAV_DATA`.
   - Fundamentals > 120 days old → flag `STALE_FUNDAMENTALS`.
   - Crypto quote > 24 hours old (for active view) → flag `STALE_CRYPTO_DATA`.
2. **Citation Completeness Gate (Deterministic):** Any quantitative claim lacking an `[E<n>]` pointer is stripped or tagged `[UNVERIFIED]`.
3. **Bias & Blind-Spot Critique (LLM):** Checks for recency bias, concentration ignoring existing portfolio holdings, missing exit-load/tax impact (Indian STCG/LTCG/VDA 30%), optimistic return extrapolation, and lack of downside scenario.
4. **Backtest Credibility Check (Deterministic + LLM):** Rejects claiming "robustness" if OOS split wasn't executed, sample < 2 years, or transaction costs/slippage = 0.
5. **Verdict Power:** Reviewer may downgrade verdict to `conditional` or `insufficient_evidence` and append mandatory caveats that the Chief Agent **cannot suppress**.

---

## 6. Local Model Budget & Prompt Discipline

| Parameter | Default Value (Local 7B–8B Model) | Purpose |
|---|---|---|
| `max_agents_per_run` | 4–6 (selective routing) | Avoids running all 12 agents for a narrow question (e.g., "Check Nifty 50 ETF"). |
| `max_context_tokens` | 8,192 (4,096 fallback) | Matches realistic RAM/CPU KV-cache budgets. |
| `max_output_tokens_specialist` | 900 | Keeps responses crisp, structured, and fast on CPU. |
| `max_output_tokens_synthesis` | 1,500 | Room for final structured recommendation + risks. |
| `max_tool_iterations` | 4 | Hard stop + forced text-only synthesis to prevent loops. |
| `max_revisions` | 1 | Reviewer triggers at most one revision pass; remaining disagreements are shown transparently. |
| `structured_output` | Ollama JSON Schema (`format`) / provider native schema | Reduces parse failures across local quantized 7B–8B models and cloud providers. |

---

## 7. Multi-Provider LLM Abstraction, BYOK & Cloud Egress Guard

RIAAN supports multiple user-selectable LLM backends behind a single provider-agnostic interface (`backend/app/ai_core/llm/`):

1. **Unified `LLMClient` Protocol:**
   - Normalizes `chat(messages, tools, response_schema, timeout)` into a common `LLMResponse` (text, structured tool calls, token usage, latency, `llm_provider`, `llm_model`).
   - **Adapters:**
     - `OllamaAdapter` *(default)* — local inference, zero network egress, serialized queue (`llm_semaphore = 1`).
     - `GeminiAdapter` — Google Gemini via user-supplied API key.
     - `AnthropicAdapter` — Anthropic Claude via user-supplied API key.
     - `OpenAICompatibleAdapter` — OpenAI, OpenRouter, Groq, LM Studio, or vLLM via base URL + optional API key.
2. **BYOK Secret Storage & Redaction:**
   - User API keys are stored encrypted at rest using the existing `SecretCipher` (Fernet) — never plaintext.
   - Settings/provider APIs return only `has_api_key: bool` and masked metadata, never raw keys.
   - `RedactingJsonFormatter` / `RedactingTextFormatter` must scrub provider API key patterns in addition to existing PII/secret rules.
3. **Cloud Egress & PII Guard:**
   - **Local Ollama** keeps all portfolio context on-device.
   - **Cloud providers (Gemini, Claude, OpenAI, etc.)** require explicit user opt-in and pass all outbound prompts/tool results through a deterministic **Cloud Egress Scrubbing Gate** that strips Indian PII and account identifiers (PAN, Aadhaar, BOID, folio numbers, account numbers, raw vault files) before external transmission.
4. **Provider & Model Provenance:**
   - Every `agent_executions`, `research_reports`, and `recommendations` record persists `llm_provider` and `llm_model` so the user always knows which model produced each analysis.
