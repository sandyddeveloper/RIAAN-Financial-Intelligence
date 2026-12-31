# RIAAN Wealth — Data Ingestion & Reconciliation Architecture Specification

> **Task:** Data Ingestion & Reconciliation (Architecture Specification)  
> **Baseline:** `1c83a90ebaccf8688097e20d69d9e5bb4f10fac1` (Market Valuation Stage 5 approved)  
> **Status:** Draft for Architecture Review (No implementation code until approved)

---

## 1. Existing Foundation & Schema Reuse

The following ORM models, constraints, and services already exist in the repository and **must** be reused rather than duplicated:

| Component | Existing Location | Key Constraints & Capabilities |
|---|---|---|
| `ExternalImport` (`external_imports`) | `backend/app/db/models/accounting/ingestion.py` | `UNIQUE(user_id, file_sha256)`, composite owner FKs (`portfolio_id`, `account_id`), `source_type` check (`groww_csv`, `groww_xlsx`, `groww_pdf`, `cas_cams`, `cas_kfintech`, `cas_nsdl_cdsl`, `generic_csv`, `generic_xlsx`, `broker_sync`, `manual_nav`), `status` check (`UPLOADED`, `PARSED`, `VALIDATED`, `PREVIEWED`, `COMMITTED`, `PARTIALLY_FAILED`, `FAILED`, `CANCELLED`), `vault_path_encrypted`, `summary_json`, row counters. |
| `ImportRecord` (`import_records`) | `backend/app/db/models/accounting/ingestion.py` | `UNIQUE(import_id, row_number)`, owner FKs to `external_imports` & `transactions`, `record_kind` check (`transaction`, `holding_snapshot`, `cash_balance`, `corporate_action`, `dividend`, `unknown`), `status` check (`STAGED`, `VALID`, `INVALID`, `DUPLICATE_EXACT`, `DUPLICATE_SUSPECTED`, `COMMITTED`, `SKIPPED_BY_USER`), `raw_payload_encrypted`, `normalized_json`, `candidate_dedup_hash`, `posted_txn_id`, `validation_errors_json`. |
| `ReconciliationRecord` (`reconciliation_records`) | `backend/app/db/models/accounting/ingestion.py` | `reconciliation_scope` (`HOLDING_QTY`, `COST_BASIS`, `CASH_BALANCE`, `MISSING_IN_LEDGER`, `MISSING_IN_EXTERNAL`, `FOLIO_MISMATCH`), `source_side` (`broker_statement`, `cas_cams`, `cas_kfintech`, `cas_nsdl_cdsl`, `manual_check`), `status` (`MATCHED`, `WITHIN_TOLERANCE`, `DISCREPANCY_OPEN`, `RESOLVED_BY_ADJUSTMENT`, `RESOLVED_BY_IMPORT`, `ACCEPTED_VARIANCE`), `ledger_value`/`external_value`/`difference`/`tolerance_used` (`NUMERIC(28, 12)`), `resolution_txn_id`, `resolution_notes`, `resolved_at`. |
| `DataProvider` & `BrokerConnection` | `backend/app/db/models/connections.py` | `access_mode = 'read_only'` DB check, `secret_ref_encrypted`, `capabilities` JSONB, `circuit_state`, `rate_limit_rpm`. |
| `Transaction` & `derive_scoped_dedup_hash` | `backend/app/db/models/accounting/ledger.py`, `backend/app/accounting/services/validation.py` | `UNIQUE(portfolio_id, dedup_hash)` (`portfolio_dedup_hash`), `external_ref_id` (`String(120)`), `import_id`, `import_record_id`, `source_type`. `derive_scoped_dedup_hash` scopes explicit hashes by `f"{user_id}:{portfolio_id}:{account_id}:explicit:{explicit_dedup_hash.lower()}"`. |
| `PortfolioRepository.acquire_portfolio_lock` | `backend/app/accounting/repositories/containers.py` | PostgreSQL `pg_advisory_xact_lock(hashtextextended('riaan:portfolio:' || :portfolio_id, 0))`. |
| `SecretCipher` | `backend/app/core/crypto.py` | Fernet authenticated encryption (AES-128-CBC + HMAC-SHA256). |

### Schema Migration Assessment
- **Stage 1 & Stage 2**: Zero new tables or schema migrations are required.
- **Stage 3 (Targeted Reconciliation Migration)**: Because `ReconciliationRecord` does not yet have dedicated columns for `run_id`, `statement_date`, `tolerance_policy_version`, `external_position_key`, or a repeatable run key, Stage 3 will add a targeted Alembic migration extending `reconciliation_records` (detailed in Section 5.1). No other schema changes are anticipated.

---

## 2. `record_kind` → Permitted Workflow Matrix (P1)

External rows are strictly segregated by `record_kind`. **Only ledger-eligible transaction rows may ever enter `PostingService`.**

| `record_kind` | Permitted Workflow | Allowed to Commit to `transactions`? | Target Downstream Engine |
|---|---|---|---|
| `transaction` | Normalize → Deduplicate → Preview → Explicit Commit | **Yes** (only allowed `TxnType` enum members: `BUY`, `SELL`, `DEPOSIT`, `WITHDRAWAL`, `FEES`, `TAX`, `INTEREST`, `TRANSFER_IN`, `TRANSFER_OUT`; `SPLIT`/`BONUS`/`MERGER`/`REINVESTMENT` must route via `corporate_action`, `ADJUSTMENT` only via explicit reconciliation resolution, `REVERSAL` only via `ReversalService`) | `PostingService.post_transaction()` |
| `dividend` | Normalize → Deduplicate → Preview → Explicit Commit (or CA cross-check) | **Yes** (`TxnType.DIVIDEND` only; checked against existing `CorporateActionApplication` to prevent duplicate dividend posting) | `PostingService.post_transaction()` |
| `holding_snapshot` | Normalize → Stage as Reference Snapshot | **Never** | `ReconciliationService` (`HOLDING_QTY`, `COST_BASIS`, `MISSING_IN_LEDGER`, `MISSING_IN_EXTERNAL`, `FOLIO_MISMATCH`) |
| `cash_balance` | Normalize → Stage as Reference Snapshot | **Never** | `ReconciliationService` (`CASH_BALANCE`) |
| `corporate_action` | Normalize → Route to Corporate Actions Workflow | **Never directly** (must create/link `CorporateAction` + `CorporateActionApplication` for preview/approval/apply) | `CorporateActionEventService` / `CorporateActionApplicationService` |
| `unknown` | Preserve in staging with validation error | **Never** (always marked `INVALID`, non-committable) | Manual inspection only |

> **Matrix-to-Enum Consistency Invariant**: Every allowed transaction type in this matrix maps 1-to-1 to `app.accounting.types.TxnType` (`StrEnum`). Stage 2 must include a unit test asserting that all matrix entries are valid `TxnType` members and that no unmapped/non-`PostingService` types are permitted.

---

## 3. Deterministic Duplicate Detection & Concurrent Safety (P1)

### 3.1 Batch-Level File Deduplication (`UNIQUE(user_id, file_sha256)`)
- Compute `file_sha256` of raw uploaded bytes before vault write or parsing.
- Look up existing `ExternalImport` for `(user_id, file_sha256)`:
  - **Same `portfolio_id` and `account_id` scope**: return the existing `import_id` idempotently (no duplicate batch or rows created).
  - **Different `portfolio_id` or `account_id` scope**: return `409 Conflict` (`DUPLICATE_IMPORT_FILE_SCOPE_MISMATCH`) **without exposing** the other portfolio's `import_id` or metadata.

### 3.2 Row-Level `candidate_dedup_hash` & `external_ref_id` Scope
- **`external_ref_id` uniqueness scope**: scoped to `(portfolio_id, account_id, source_type, external_ref_id)`—never assumed globally unique across different brokers/sources.
- **Canonical row hash (`candidate_dedup_hash`)**:
  ```text
  canonical_key = sha256(join("|", [
      str(portfolio_id),
      str(account_id),
      source_type if external_ref_id else "",
      external_ref_id or "",
      str(instrument_id) if instrument_id else "",
      txn_type,
      trade_date.isoformat(),
      format_12dp(quantity),
      format_10dp(unit_price),
      format_6dp(net_amount),
      currency,
      str(occurrence_index),
  ]))
  ```
- When posting via `PostingService`, pass `explicit_dedup_hash = candidate_dedup_hash`. `derive_scoped_dedup_hash()` deterministically derives `sha256(f"{user_id}:{portfolio_id}:{account_id}:explicit:{candidate_dedup_hash}")`, which is enforced at the DB level by `UNIQUE(portfolio_id, dedup_hash)`.

### 3.3 Occurrence Counting, Intra-File Ordering & Concurrency
1. **With `external_ref_id` present**: `occurrence_index = 0`.
2. **Without `external_ref_id`**:
   - Group rows within the batch by the economic tuple `(portfolio_id, account_id, instrument_id, txn_type, trade_date, qty_12dp, unit_price_10dp, net_amount_6dp, currency)`.
   - Sort rows deterministically within each tuple group by `(execution_timestamp_utc_or_max, row_number ASC)`.
   - Assign `occurrence_index = 1, 2, ..., F` inside the batch.
   - Count existing committed non-reversed rows $E$ in `transactions` matching the exact economic tuple for `(user_id, portfolio_id, account_id)`.
   - Rows with `occurrence_index <= E` are marked `DUPLICATE_EXACT`; rows with `occurrence_index > E` when $E > 0$ are marked `DUPLICATE_SUSPECTED` (requiring explicit user decision); when $E = 0$, all $F$ rows are `VALID` with `occurrence_index = 1..F`.
3. **Concurrent Imports & Retry Behavior**:
   - **Pre-commit preview** computes tentative duplicate statuses without holding a long lock.
   - **Commit** acquires `PortfolioRepository.acquire_portfolio_lock(portfolio_id)` **first**, then re-runs exact/occurrence/fuzzy duplicate checks against committed `transactions` inside the lock before posting.
   - If two concurrent imports of the same economic transactions commit back-to-back: the first commits and inserts `transactions`; the second acquires the lock, re-reads committed rows, sees `E` increased (or `dedup_hash` present), and blocks duplicate posting (`DUPLICATE_EXACT` / `DUPLICATE_SUSPECTED`), never double-posting.
   - **Interrupted/failed commit retry**: Because `commit` is atomic (Section 4), an interrupted commit leaves `posted_txn_id = NULL` on all rows of that attempt; retrying `commit` re-evaluates cleanly under the lock. Already-committed rows (`status = 'COMMITTED'`, `posted_txn_id IS NOT NULL`) are skipped idempotently.

---

## 4. Selective Atomic Batch Commit & `PARTIALLY_FAILED` Semantics (P1)

### 4.1 Explicit State Semantics
- `VALIDATED` / `PREVIEWED`: All rows staged and classified (`VALID`, `INVALID`, `DUPLICATE_EXACT`, `DUPLICATE_SUSPECTED`).
- `COMMITTED`: Every committable row in the batch was committed (or explicitly `SKIPPED_BY_USER` / `DUPLICATE_EXACT`), with **zero** `INVALID` rows remaining.
- `PARTIALLY_FAILED`: Pre-commit validation left `>= 1` `INVALID` rows in the batch while the user committed the valid subset. (Never means half of a selected commit set was written while the other half failed.)
- `FAILED`: Batch-level failure (e.g., unreadable/corrupted file, macro/formula rejection, vault failure) or unrecoverable batch error; **zero** ledger transactions posted.

### 4.2 Commit Transaction Boundary
1. Open a single function-scoped DB transaction (`Depends(get_db_session, scope="function")`).
2. Acquire `PortfolioRepository.acquire_portfolio_lock(portfolio_id)` and lock the `ExternalImport` row (`SELECT ... FOR UPDATE`).
3. Re-read `ImportRecord` rows and user decisions (`commit` vs `skip` for `DUPLICATE_SUSPECTED`).
4. Re-verify duplicate status under the portfolio lock.
5. For each selected row (`record_kind IN ('transaction', 'dividend')` and eligible):
   - Post via `PostingService.post_transaction()` with `import_id`, `import_record_id`, `source_type`, `external_ref_id`, and `explicit_dedup_hash`.
   - Update `ImportRecord.status = 'COMMITTED'` and `ImportRecord.posted_txn_id = txn.id`.
6. **All-or-nothing selected commit set**: If *any* selected row fails validation or DB posting during step 5, **roll back the entire commit transaction** so zero partial `Transaction` rows are committed, preserving the staged `ExternalImport` and `ImportRecord` rows for user inspection/correction/retry.
7. Repeated identical `commit` calls after success are **idempotent**: if no uncommitted selected rows remain, return the existing batch summary without re-posting.

---

## 5. Repeatable Reconciliation & Source-Specific Semantics (P2)

### 5.1 Reconciliation Run Identity & Persistence (Stage 3 Migration)
- **Targeted `reconciliation_records` Migration & Safe Backfill**: Add the following columns and constraint to `reconciliation_records` in four safe steps:
  1. **Add nullable columns**: `run_id` (`UUID`, nullable), `statement_date` (`Date`, nullable), `tolerance_policy_version` (`String(16)`, nullable, server_default `'v1'`), `external_position_key` (`String(128)`, nullable — folio / demat BOID / sub-account holding key), `run_key_sha256` (`String(64)`, nullable), and `is_legacy_backfill` (`Boolean`, `NOT NULL`, `server_default=false` for all new rows).
  2. **Deterministic SQL backfill** for any pre-existing `reconciliation_records` rows:
     - `is_legacy_backfill = true` *(explicitly marks backfilled rows as legacy)*
     - `run_id = id` *(synthetic per-record identity, **not** a recovered historical batch grouping)*
     - `statement_date = as_of_date` *(synthetic fallback, **not** an observed external statement date)*
     - `tolerance_policy_version = 'v1'`
     - `run_key_sha256 = encode(sha256(convert_to(concat_ws('|', user_id::text, portfolio_id::text, COALESCE(account_id::text, ''), source_side, COALESCE(import_id::text, ''), as_of_date::text, as_of_date::text, reconciliation_scope, COALESCE(instrument_id::text, ''), '', COALESCE(unit_or_currency, ''), 'v1', id::text), 'UTF8')), 'hex')` *(appending `id::text` for legacy rows guarantees collision-free backfill; new Stage 3 runs omit `id`)*.
  3. **Enforce `NOT NULL`**: Alter `run_id`, `statement_date`, `tolerance_policy_version`, and `run_key_sha256` to `NOT NULL`.
  4. **Constraints, Indexes & Legacy Read Rule**: Add `CHECK (char_length(run_key_sha256) = 64)`, index on `run_id`, and `UNIQUE(portfolio_id, run_key_sha256)`, with a reversible `downgrade()` tested via `upgrade -> downgrade -> upgrade` against non-empty rows in PostgreSQL 18. Reconciliation logic, API read models, and reports must surface `is_legacy_backfill` and must **never** present fallback `statement_date` or synthetic `run_id` values on legacy rows as verified historical source facts.
- **Deterministic `run_key_sha256`**:
  - SHA-256 of `(user_id, portfolio_id, account_id_or_empty, source_side, import_id_or_empty, statement_date, as_of_date, reconciliation_scope, instrument_id_or_empty, external_position_key_or_empty, unit_or_currency_or_empty, tolerance_policy_version)`.
- **Statement Date vs Upload Date**: `statement_date` (from the external file/snapshot) is the authoritative comparison date for `as_of_date` ledger reconstruction (`PositionSnapshot` / `CashBalance` on or before `as_of_date`), never the upload timestamp.
- Re-running reconciliation for the same `run_key_sha256` **updates/refreshes** `MATCHED`, `WITHIN_TOLERANCE`, or `DISCREPANCY_OPEN` records in place (and updates `run_id`) rather than inserting duplicate `ReconciliationRecord`s, while **never overwriting** already-resolved records (`RESOLVED_BY_ADJUSTMENT`, `RESOLVED_BY_IMPORT`, `ACCEPTED_VARIANCE`).
- **Instrument & FX Policy**: Comparisons pin `FinancialInstrument.id` (resolved via `InstrumentIdentifier`) and compare in native instrument/cash currency first; base-currency `COST_BASIS` comparisons convert using the `ValuationService` bounded FX policy as of `as_of_date` and flag `MISSING_FX` rather than assuming parity.

### 5.2 Source-, Currency-, Asset-Class- & Scope-Specific Tolerances
Tolerances are selected by `(source_side, asset_group, currency, reconciliation_scope)` under an explicit versioned `tolerance_policy_version` (e.g., `"v1"`):

| Scope | Source / Asset Class | Tolerance Policy | Methodology Distinction |
|---|---|---|---|
| `HOLDING_QTY` | `IN_EQUITY` / `GLOBAL_EQUITY` / `ETF` (whole shares) | `0` (exact) | Any difference → `DISCREPANCY_OPEN` |
| `HOLDING_QTY` | `MUTUAL_FUND` (`cas_cams`, `cas_kfintech`, `groww_*`) | `±0.001` units | `0 < |diff| <= 0.001` → `WITHIN_TOLERANCE` |
| `HOLDING_QTY` | `CRYPTO` | `±0.00000001` units | `0 < |diff| <= 1e-8` → `WITHIN_TOLERANCE` |
| `CASH_BALANCE` | `INR` | `±0.01` INR | Matches broker *ledger cash* vs `trade_date_balance` and *withdrawable cash* vs `settled_balance` / `available_balance` |
| `CASH_BALANCE` | `USD` / `EUR` / `GBP` | `±0.01` in native currency | Same basis-matched comparison |
| `COST_BASIS` | `cas_*` / `broker_statement` | `max(currency_quantum_1_unit, 0.1% of external_value)` (e.g., `₹1.00` for INR, `$0.01` for USD) | **Methodology tag**: if broker reports `FIFO` while ledger uses `WAC` (with matching quantities), tag `methodology_difference = "FIFO_VS_WAC"` in summary metadata so genuine missing-lot/fee errors are distinguished from expected accounting-basis differences |
| `MISSING_IN_LEDGER` / `MISSING_IN_EXTERNAL` / `FOLIO_MISMATCH` | All | `0` (exact) | Always `DISCREPANCY_OPEN`; never silently dropped |

---

## 6. Auditable & Constrained Resolution Decisions (P2)

1. **Import Duplicate Decisions (`DUPLICATE_SUSPECTED`)**:
   - Stored in `ImportRecord.normalized_json["resolution"]` as `{ "decided_by": user_id, "decided_at": utc_iso, "action": "commit" | "skip", "reason": str, "candidate_match_txn_id": uuid | null }` alongside `ImportRecord.status` (`COMMITTED` or `SKIPPED_BY_USER`), plus an `audit_events` entry.
   - **Immutability**: Once an `ImportRecord` transitions to `COMMITTED` or `SKIPPED_BY_USER`, its decision cannot be mutated.
2. **Reconciliation Discrepancy Resolution (`ReconciliationRecord`)**:
   - **`ACCEPTED_VARIANCE`**: Requires non-empty `resolution_notes` (`min_length=3`); sets `resolved_at = now_utc`; emits `audit_events`.
   - **`RESOLVED_BY_IMPORT`**: Requires `resolution_txn_id` pointing to a `Transaction` with `status = 'posted'` belonging to the **exact same `(user_id, portfolio_id)`** (and `account_id` if the discrepancy is account-scoped); rejects staged/unposted/reversed/cross-portfolio transactions.
   - **`RESOLVED_BY_ADJUSTMENT`**: Posts an explicit `TxnType.ADJUSTMENT` via `PostingService` under `acquire_portfolio_lock(portfolio_id)` with mandatory `resolution_notes` and a deterministic idempotency key derived from `f"recon-adj:{record_id}"` so duplicate submissions cannot post two adjustments.
   - Once resolved, a `ReconciliationRecord` cannot be resolved a second time (`409 Conflict`).

---

## 7. Input Hardening & Two-Pass Excel Formula Detection (P2)

- **File limits**: Max 20 MiB upload size; max 50,000 rows per batch; magic-byte/MIME check; `.xlsm` rejected; basename-only `original_filename` sanitization.
- **Two-Pass Excel Formula Inspection**:
  1. **Pass 1 (`openpyxl.load_workbook(..., read_only=True, data_only=False)`)**: Inspect every non-empty cell in target sheets. If any cell's raw value is a formula string starting with `=` (or openpyxl `ArrayFormula` / formula data type `data_type == 'f'`), **reject the workbook immediately** as `FAILED` (`FORMULA_INJECTION_OR_DYNAMIC_FORMULA_REJECTED`)—even if cached values are missing or stale.
  2. **Pass 2 (`openpyxl.load_workbook(..., read_only=True, data_only=True)`)**: Read static cell values only after Pass 1 confirms zero formulas exist.
- **CSV Formula Sanitization**: Reject or neutralize leading `=`, `+`, `-`, `@` formula-injection prefixes on text cells (while allowing signed numeric strings in numeric columns).

---

## 8. Plaintext-Free Streaming Upload, Vault Failure & Crash-Recovery Contract (P1/P2)

Plaintext uploaded bytes and PDF passwords **never** touch disk (including OS temp directories), PostgreSQL, Redis, or logs.

1. **Raw-Body Streaming In-Memory Upload (No `multipart/form-data`, `UploadFile`, or `SpooledTemporaryFile`)**:
   - `POST /portfolios/{portfolio_id}/imports` accepts a **raw binary request body** (`application/octet-stream` or explicit source MIME) with metadata (`source_type`, `original_filename`, optional `account_id`, `statement_from`, `statement_to`) passed as validated query parameters and optional PDF password passed in `X-PDF-Password` (consumed strictly in memory; **must be redacted from reverse-proxy, application HTTP/access, exception, and observability/telemetry logs**, and never stored).
   - Because `multipart/form-data` / `UploadFile` / `python-multipart` is **never invoked**, `SpooledTemporaryFile` disk spooling cannot occur.
   - The endpoint reads `request.stream()` directly into a bounded in-memory `bytearray`, checking `Content-Length` upfront and aborting **immediately** with `413 Payload Too Large` if cumulative streamed bytes exceed the 20 MiB cap.
   - Stage 1 tests must explicitly verify (for both normal and >20 MiB oversized uploads) that zero plaintext files are created in `TMPDIR`/`TEMP`, application vault storage, or logs.
2. **Order of Operations (Stream → Hash → Encrypt → Vault → DB)**:
   - Validate size/MIME/filename and compute `file_sha256` **in memory**.
   - Check `UNIQUE(user_id, file_sha256)` first.
   - Encrypt bytes in memory via `SecretCipher` and write atomically (`<uuid>.enc.tmp` → `os.replace` → `<uuid>.enc`, `0600` perms).
   - Execute DB transaction to insert `ExternalImport` + `ImportRecord`s + `audit_events`.
3. **Failure & Recovery Matrix**:
   - **Vault write succeeds, DB transaction fails/rolls back**: `finally` cleanup deletes `<uuid>.enc` immediately; any crash-left orphan `.enc` files not referenced by any `ExternalImport.vault_path_encrypted` are swept by an idempotent orphan-cleanup routine.
   - **DB row created, encryption/vault write fails**: DB transaction rolls back; a separate committed audit transaction records `ExternalImport.status = 'FAILED'` (`vault_path_encrypted = None`) + `audit_events` before returning HTTP error.
   - **Crash during parsing after partial staging**: Parsing runs inside a single DB transaction (or marks `ExternalImport.status = 'FAILED'` on exception via separate committed transaction); incomplete `UPLOADED`/`PARSED` batches older than recovery threshold can be cleanly retried or marked `FAILED` without leaving partial `transactions`.

---

## 9. Staged Implementation Sequence

| Stage | Scope |
|---|---|
| **Stage 1** | Provider & broker-connection read/health services, Fernet encrypted local vault + orphan cleanup, `ExternalImport` upload hardening, two-pass formula/macro/MIME/size guards, failed-import audit persistence (no ledger posting yet). |
| **Stage 2** | Pure parsers (Groww CSV/XLSX, Generic CSV/XLSX, CAS foundation), `InstrumentIdentifier` resolution, `Decimal` normalization, two-layer deterministic deduplication (`occurrence_index`, cross-source fuzzy matching). |
| **Stage 3** | Selective atomic batch commit under `acquire_portfolio_lock` + `PostingService`, corporate-action cross-check, 3-way reconciliation engine with repeatable run identity and source/currency-specific tolerances, constrained resolution workflows. |
| **Stage 4** | Ingestion, reconciliation & provider/connection HTTP APIs (`scope="function"`, `StrictRequestModel`, `401`/`403`/`404` isolation, `Decimal` string serialization). |
| **Stage 5** | End-to-end PostgreSQL 18 integration, concurrency, crash-recovery & security tests, and final audit. |
