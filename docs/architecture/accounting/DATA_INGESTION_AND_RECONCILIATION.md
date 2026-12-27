# RIAAN Wealth — Data Ingestion & Reconciliation Design

> **Task:** 3.1 (Architecture, Domain Model & Database Design — Documentation Only)
> **Key Principle:** External data ingestion is **completely decoupled** from accounting calculations. Untrusted files and API payloads never write directly into the committed ledger without staging, validation, deduplication, and explicit user preview/approval.

---

## 1. End-to-End Staged Pipeline

```mermaid
flowchart LR
    UP["Source Input<br/>(Groww CSV/XLSX,<br/>CAMS/KFintech/NSDL CAS PDF,<br/>Generic CSV/XLSX,<br/>Future Read-Only Broker API)"]
    HASH["1. Validate Size/MIME<br/>& Compute SHA-256"]
    VAULT["2. Encrypt Raw File<br/>into Local Vault<br/>(Fernet via SecretCipher)"]
    STAGE["3. Parse into<br/>import_records<br/>(Raw JSON Encrypted)"]
    NORM["4. Normalize & Resolve<br/>instrument_identifiers"]
    DEDUP["5. Deduplicate<br/>(File SHA-256 + Row<br/>dedup_hash + Fuzzy Check)"]
    PREV["6. User Preview<br/>(Valid / Invalid /<br/>Exact Dup / Suspected Dup)"]
    COMMIT["7. Selective Atomic Commit<br/>→ Ledger transactions<br/>+ audit_events"]
    RECON["8. 3-Way Reconciliation<br/>→ reconciliation_records"]

    UP --> HASH --> VAULT --> STAGE --> NORM --> DEDUP --> PREV --> COMMIT --> RECON
```

### Batch Status Lifecycle (`external_imports.status`)
`UPLOADED` → `PARSED` → `VALIDATED` → `PREVIEWED` → `COMMITTED` | `PARTIALLY_FAILED` | `FAILED` | `CANCELLED`

- **Partial Failure Support:** If a 250-row Groww CSV has 245 valid rows and 5 malformed rows, the batch **does not** silently drop the 5 bad rows or force all-or-nothing loss. Valid rows can be committed (setting batch `status = 'PARTIALLY_FAILED'`), while the 5 bad rows remain preserved in `import_records` with `status = 'INVALID'` and structured `validation_errors_json` so the user can inspect, fix, or skip them explicitly.
- **Failed Audit Persistence (Task 2.2 Lesson):** Rejected or failed imports commit their `external_imports.status = 'FAILED'`, redacted `error_summary`, and `audit_events` record cleanly inside a committed transaction before returning the HTTP error response — avoiding the rollback-loses-audit-event issue noted in Task 2.2.

---

## 2. Supported Ingestion Sources

| Source Type | Formats | Parsing Strategy | Zero-Cost Status | Security / Privacy Handling |
|---|---|---|---|---|
| **Groww Statements** | `.csv`, `.xlsx`, `.pdf` (tradebook, holdings snapshot, order history export, MF statement) | Header-signature auto-detection + versioned parser (`groww_csv_v1`, `groww_xlsx_v1`). Parse equity/ETF/MF sheets separately. | **Free** (manual user export; matches ₹0 API budget). | Raw file encrypted in vault; column mapping tolerant to header casing/date formats (`DD-MM-YYYY` vs `YYYY-MM-DD`). |
| **Mutual Fund CAS (CAMS / KFintech)** | Password-protected PDF mailback | Local open-source parsing (e.g., `casparser`, MIT — *evaluate & pin in Task 4*). **Zero cloud PDF upload!** | **Free** (official RTA email statement; discovers unknown MF holdings automatically). | **PDF password exists ONLY in memory** during parse request — NEVER written to DB, disk, Redis, logs, or audit events! |
| **Depository CAS (NSDL / CDSL)** | Password-protected PDF | Local parsing for demat holdings & equity/ETF reconciliation baseline. | **Free** (monthly email statement). | NSDL BOID (`IN` + 14 digits) & CDSL BOID (16 digits) encrypted at rest and redacted in logs (`[REDACTED_BOID]`). |
| **Generic CSV / Excel** | `.csv`, `.xlsx` | User-assisted column mapping template saved in `external_imports.summary_json`. Supports bank/crypto/US broker statements. | **Free**. | Formula-injection sanitization (`=`, `+`, `-`, `@` stripped on export; openpyxl `data_only=True, read_only=True` prevents macro execution!). |
| **Future Read-Only Broker APIs** | REST JSON (e.g., Groww read-only trial/API if enabled later) | Adapter emits the **exact same `import_records` rows** as file imports! Checks `assert_capabilities_read_only()` on every call. | Deferred / optional (Task 4). | API tokens stored in OS keyring; only Fernet-encrypted reference pointer in `broker_connections.secret_ref_encrypted`. |

### Input Safety & Hardening Rules
- File size cap (configurable, default **20 MiB** per upload).
- Magic-byte / MIME verification (reject disguised executables or HTML files).
- Reject ZIP-bombs / oversized Excel sheets (`max_rows` limit, e.g., 50,000 rows per batch).
- Ignore Excel macros (`.xlsm` rejected by default).
- Sanitize `original_filename` to basename only (prevent path traversal; actual vault filename is a random UUID).
- Reject formula/script execution in parsers.

---

## 3. Two-Layer Duplicate Prevention

### Layer 1: Batch-Level File Deduplication
- Compute `file_sha256` of raw uploaded bytes before decrypt/parse.
- Enforced by DB `UNIQUE(user_id, file_sha256)` on `external_imports`.
- Re-uploading the exact same Groww CSV or CAS PDF is rejected deterministically with reference to the prior `import_id` (no duplicate rows created).

### Layer 2: Row-Level Transaction Deduplication
1. **Exact Match (`dedup_hash`):**
   ```
   SHA-256(
     canonical_join("|", [
       portfolio_id,
       account_id,
       source_ref_or_external_id_if_present,
       instrument_id,
       txn_type,
       trade_date_iso,
       normalized_quantity_12dp,
       normalized_unit_price_10dp,
       normalized_net_amount_6dp,
       currency,
       same_day_occurrence_index  # distinguishes legitimate identical SIP/split fills on same day!
     ])
   )
   ```
   - Enforced at DB level by `UNIQUE(portfolio_id, dedup_hash)` on `transactions`.
   - **Deterministic Same-Day Occurrence Matching (Overlapping Files):**
     - *Case A — `external_ref_id` present* (broker trade/order ID): set `occurrence_index = 0`; `external_ref_id` uniquely keys `dedup_hash` across any file overlap.
     - *Case B — `external_ref_id` absent* (e.g., basic CSV export with two identical `10 share @ ₹100` fills on the same day):
       1. Group rows inside the uploaded file by the canonical tuple `(portfolio_id, account_id, instrument_id, txn_type, trade_date, qty_12dp, unit_price_10dp, net_amount_6dp, currency)`.
       2. Sort rows deterministically within each tuple group by explicit row timestamp (if present), else `row_number` ascending.
       3. Assign `occurrence_index = 1, 2, ..., F` inside the file.
       4. Count existing committed rows $E$ already in `transactions` matching the exact same tuple:
          - Rows with `occurrence_index <= E` are marked **`DUPLICATE_EXACT`** (already committed from an earlier overlapping export).
          - Rows with `occurrence_index > E` are marked **`DUPLICATE_SUSPECTED`** when $E > 0$ (prompting user preview: *"File contains $F$ matching rows; ledger already has $E$ committed"* — prevents both double-counting an overlapping export **and** silently dropping a legitimate extra split fill!). When $E = 0$, all $F$ rows are `VALID` and commit with distinct `occurrence_index` values `1..F`.
2. **Suspected Cross-Source Duplicate (`DUPLICATE_SUSPECTED`):**
   - Example: User imports Groww MF CSV *and* later imports CAMS CAS PDF covering the same month. `external_ref_id` differs, dates may differ by ±1 settlement day, and MF unit rounding may differ by `±0.001`.
   - Fuzzy matcher flags `status = 'DUPLICATE_SUSPECTED'` with `candidate_match_txn_id` in `normalized_json`. **User MUST explicitly choose** `skip` or `commit` during preview — never auto-skipped silently and never auto-duplicated silently!

---

## 4. Source Provenance & Vault Storage

- **Local Encrypted Vault:** e.g., `<app_data_dir>/vault/<user_id>/<uuid>.enc` (permissions `0700` dir, `0600` file).
  - Encrypted via Fernet (`SecretCipher` in [`backend/app/core/crypto.py`](file:///home/antigravity/sandyddeveloper/RIAAN-Financial-Intelligence/backend/app/core/crypto.py)).
  - **Key Separation:** The Fernet master key MUST **never** be stored beside encrypted vault files or inside the database/vault directory; it is supplied via OS keyring / protected environment variable with a documented offline backup & recovery procedure.
  - For files > 1 MiB, stream/encrypt in authenticated chunks (or envelope-encrypt with a per-file random key wrapped by `SecretCipher`) to keep RAM usage low on CPU-only hosts.
- **Row-Level Provenance:** Every committed `transactions` row stores `source_type`, `import_id`, `import_record_id`, and optional `external_ref_id`, while `import_records.raw_payload_encrypted` preserves the exact original row encrypted at rest.
- **Log Safety:** Ingestion logs emit only batch ID, parser version, source type, and aggregate integer counts (`total=120, valid=118, invalid=2`) — **never** file contents, PAN, folio numbers, symbol names, or rupee amounts.

---

## 5. Three-Way Reconciliation Engine

RIAAN reconciles **three independent truth views** for any `as_of_date`:
1. **Internal Ledger** (`position_snapshots`, `cash_balances` rebuilt from `transactions`).
2. **Broker Statement** (Groww holdings CSV / tradebook / future read-only sync).
3. **RTA / Depository CAS** (CAMS / KFintech / NSDL / CDSL consolidated statements — **highest statutory authority** for Indian mutual funds and demat equities).

### Mismatch Categories Recorded in `reconciliation_records`

| `reconciliation_scope` | Example Condition | Tolerance Default | Required Resolution Path |
|---|---|---|---|
| `HOLDING_QTY` | Ledger shows `102.345` MF units; CAS shows `102.344` units. | `0` for whole shares; `±0.001` flagged `WITHIN_TOLERANCE` for MFs. | User reviews → either accepts rounding variance (`ACCEPTED_VARIANCE`) or posts explicit `ADJUSTMENT` with notes (`RESOLVED_BY_ADJUSTMENT`). |
| `COST_BASIS` | Ledger WAC cost ≠ broker UI avg cost (e.g., missing stamp duty, pre-history transfers, or FIFO vs WAC mismatch). | `₹1.00` or `0.1%` configurable. | Verify method difference (`FIFO` vs `WAC`) first; else import missing historical buy or record adjustment. |
| `CASH_BALANCE` | Broker cash statement ≠ ledger `cash_balances` (e.g., missing bank deposit, dividend, DP charge, T+1 settlement timing, or missing holiday calendar). | `₹0.01`. | **Match bases first:** compare broker *ledger cash* vs `trade_date_balance`, and broker *withdrawable/settled cash* vs `settled_balance` / `available_balance`. Distinguish `NEGATIVE_SETTLED_UNSETTLED_TIMING` vs `NEGATIVE_CASH_OUT_OF_ORDER` and surface `SETTLEMENT_DATE_UNCONFIRMED` rows explicitly; import missing txn (`RESOLVED_BY_IMPORT`). |
| `MISSING_IN_LEDGER` | Holding appears in CAS/broker statement but has `0`/no row in ledger (e.g., newly discovered MF folio or bonus share). | Exact. | **Never discard!** Stored as `DISCREPANCY_OPEN`; prompts user to import statement history or post `BONUS`/`TRANSFER_IN`. |
| `MISSING_IN_EXTERNAL` | Ledger shows open holding absent from CAS/broker (e.g., unrecorded redemption or wrong account). | Exact. | Stored as `DISCREPANCY_OPEN`; prompts user to record missing `SELL`/`TRANSFER_OUT` or verify account mapping. |
| `FOLIO_MISMATCH` | Same MF scheme mapped under wrong folio/account. | Exact. | User confirms folio mapping; optional `TRANSFER_OUT` + `TRANSFER_IN` correction. |

> **Golden Rule:** Unmatched records are **never silently dropped or auto-adjusted**. Every open discrepancy surfaces in the desktop/mobile reconciliation view and adds a data-quality warning to `portfolio_valuations.warnings_json`.
