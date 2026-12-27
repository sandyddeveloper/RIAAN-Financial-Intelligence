# RIAAN Wealth — Security & Read-Only Permission Architecture

> **Core Invariant:** RIAAN Wealth is strictly **recommendation-only**. It must possess **zero technical capability** to place, modify, or cancel orders; purchase/redeem mutual funds; alter SIP mandates; transfer or withdraw funds; or modify broker account settings.
> **Design Mandate:** Enforce this structurally across **5 independent defense layers** — never rely solely on LLM system prompts.

---

## 1. Forbidden Capabilities (Hard Prohibition List)

The following operations MUST NOT exist as routes, service methods, tool definitions, broker SDK calls, or background tasks anywhere in RIAAN:

1. Placing equity / ETF / F&O / crypto orders.
2. Modifying or cancelling open orders.
3. Purchasing or redeeming mutual fund units.
4. Creating, pausing, modifying, or cancelling SIP / STP / SWP mandates.
5. Transferring funds, initiating UPI/IMPS/NEFT payments, or withdrawing cash.
6. Modifying broker account settings, pledges, nominations, or API permissions.
7. Executing arbitrary shell commands (`bash`, `subprocess`) or filesystem writes requested by an LLM.

---

## 2. Five-Layer Read-Only Enforcement Boundary

| Layer | Technical Enforcement Mechanism | How It Fails Closed |
|---|---|---|
| **1. API Layer (FastAPI)** | No order/trade/transfer/mandate routes are registered in `/api/v1/*`. Automated contract test asserts the generated OpenAPI schema contains zero forbidden verbs/paths (`place_order`, `redeem`, `withdraw`, `sip_modify`, etc.). | Any request to a non-existent mutating endpoint returns `404`/`405`. |
| **2. Service Layer (Domain)** | Broker integration services only implement a narrow Python `Protocol`: `ReadOnlyBrokerAdapter` (`get_holdings`, `get_positions`, `get_trade_history`, `get_profile_summary`). Database table `broker_connections` includes `CHECK (access_mode = 'read_only')`. | Type system, DB check constraint, and unit tests block write methods from ever being defined or instantiated. |
| **3. Tool Registry Layer (`ai_core`)** | Replicating the verified `ToolRegistry` / `host_tool_name()` firewall pattern from `Vibe-Trading`: every registered tool must have `is_readonly = True` (or explicit non-trading memory/report flag), `is_trading_tool = False`, and its name is checked against a blocklist (`place_order`, `cancel_order`, `modify_order`, `redeem`, `transfer`, `withdraw`, `mandate`, `broker_write`, `trading_`). | Registration raises `SecurityPolicyError` at startup; runtime dispatch re-checks policy before invoking `.execute()`. |
| **4. Agent Layer (`agents/`)** | Each of the 12 agents receives a minimal explicit tool allowlist (least privilege). Output post-validator flags any text claiming an order was executed or submitted. Agents have zero access to HTTP clients, SDK objects, or secret vaults. | An agent hallucinating or tricked via prompt injection literally has no callable handle to execute anything. |
| **5. Broker Integration Layer** | Broker adapter wraps third-party SDKs (e.g., optional Groww read-only client) inside an isolated read-only facade **without exposing mutating SDK methods**. When creating broker API keys, user is instructed to disable trading/order permissions where the broker supports scoped keys. Crypto uses **CCXT public unauthenticated endpoints only** (zero exchange API keys stored!). | Even if a caller somehow obtained the facade object, no mutating method is bound on it. |

---

## 3. Credential, PII & Secrets Architecture

- **Never in Prompts, Memory, or Logs:**
  - All API keys, DB passwords, Groww tokens, and CAS PDF passwords live in the **OS keyring** (via Python `keyring` / Secret Service) or an **age/Fernet-encrypted config vault** whose master key is supplied via host environment/keyring — **never** in `.env` files committed to Git or mounted writable into containers (avoiding Vibe-Trading's writable `agent/.env` Docker mount risk).
  - `agent_messages`, `research_memory`, `audit_logs`, and application logs pass through a mandatory **redaction pipeline** before write or stdout emission.
- **Indian PII Masking & Write Blocker** (extending Vibe-Trading's `memory/store.py` `find_sensitive()` pattern):
  - **PAN:** `[A-Z]{5}[0-9]{4}[A-Z]` → blocked from memory/LLM prompts (masked as `XXXXX1234X` if needed in UI).
  - **Aadhaar:** 12-digit Verhoeff/grouped pattern → blocked completely.
  - **Demat BOID / Client ID:** 16-digit CDSL / `IN`+14-digit NSDL → masked in logs & excluded from prompts.
  - **Folio Numbers:** Stored encrypted/masked (`****1234`); replaced with internal `folio_alias` before reaching any LLM.
  - **Bank Account / IFSC / UPI ID / Payment Card (Luhn):** Blocked from `research_memory` and LLM context.
  - **API Keys / Bearer Tokens / JWTs / Passwords:** Regex + entropy scrubber.
- **CAS PDF Handling:**
  - PDF password is held strictly in memory during parsing and **zeroed/discarded immediately** after extraction — never persisted in PostgreSQL, Redis, or logs.
  - Raw CAS PDFs are stored encrypted-at-rest inside `/data/vault/cas/` with restrictive POSIX permissions (`0600`).

---

## 4. Network, API & Container Hardening

| Control | Specification |
|---|---|
| **Authentication** | Single-owner local login using **Argon2id** password hashing, short-lived JWT access tokens (15 min), HTTP-only `SameSite=Strict` refresh cookie (or secure Bearer token for React Native mobile), brute-force rate limit via Redis. |
| **CORS & DNS Rebinding** | Explicit origin allowlist (never `*` with credentials). Strict `Host` header check allowing only loopback + configured LAN/Tailscale hostnames (adapted from Vibe-Trading `api/security.py`). |
| **SSE Security** | Single-use, short-TTL (30s) SSE tickets minted over authenticated POST before opening `EventSource` streams (avoids passing JWTs in URL query strings). |
| **Remote / Mobile Access** | Bind Docker services to `127.0.0.1` by default. Access from smartphone strictly over **Tailscale / WireGuard private mesh VPN** — never open unauthenticated ports on a public router. |
| **Container Hardening** | Non-root user, `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`, `read_only: true` root filesystem with explicit `tmpfs` (`/tmp`) and data volumes, CPU/RAM/PID limits on backtest workers. |
| **Prompt Injection Defense** | External text (company filings, news snippets, scraped metadata, CAS remarks) is wrapped in `<untrusted-data source="...">` tags and explicitly treated as passive observations. HTML rendered in UI is sanitized using `nh3` / DOMPurify. |
| **Supply Chain** | Lockfiles committed (`uv.lock` / `requirements.lock`, `package-lock.json`); automated `pip-audit` / `npm audit` and `ruff` checks in Task 10. |
| **Database Integrity** | Parameterized SQLAlchemy queries only; `BEFORE UPDATE OR DELETE` triggers protecting `audit_logs` and committed `transactions`. |

---

## 5. Tamper-Evident Audit Logging

Adapted conceptually from Vibe-Trading's `governance/ledger.py`, moved into PostgreSQL `audit_logs` to avoid `O(n)` full-file rescans on every append:
- Each event stores `seq`, `prev_record_hash`, and `record_hash = SHA256(seq || prev_record_hash || canonical_json(payload_redacted))`.
- Append occurs inside a serialized transaction (reading only the latest row hash — `O(1)` append, full-chain verify run nightly by scheduler).
- Audited events: logins/failed logins, CAS imports, reconciliation discrepancies, broker syncs, recommendation generation & reviewer verdicts, settings changes, backup/restore events, any blocked tool/policy violation.

---

## 6. Residual Risk & Honest Limitations

- **Local Machine Compromise:** If an attacker gains root/OS access to the host laptop/server, encrypted local data and unlocked OS keyrings are exposed. Mitigation: full-disk encryption (FileVault / BitLocker / LUKS) + strong OS login + auto-lock.
- **Third-Party API Keys (Optional Groww Trial):** Because broker APIs often bundle read + trade privileges under a single session token, RIAAN's code-level firewall protects against *RIAAN* placing orders, **not** against the token leaking elsewhere on the host. Mitigation: keep tokens strictly in OS keyring, expire daily, and skip broker API altogether if CSV/CAS meets your workflow.
- **LLM Output Accuracy:** Local models can still produce flawed qualitative reasoning. Mitigation: deterministic financial math, mandatory `[E<n>]` citation validator, Independent Reviewer, and explicit UI disclaimer (*"Recommendation-only. Not SEBI-registered investment advice."*).
