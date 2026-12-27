# RIAAN Wealth — Database Setup & Schema Guide (Task 2)

> **Engine:** PostgreSQL 16 (`postgres:16-alpine`)
> **Driver:** `asyncpg` (SQLAlchemy 2.x async)
> **Migrations:** Alembic (async `env.py`)

## 1. Resource-Optimized PostgreSQL Configuration

Tuned inside `docker-compose.yml` for a single-user local host:
- `shared_buffers=64MB`
- `work_mem=4MB`
- `maintenance_work_mem=32MB`
- `max_connections=20`
- `synchronous_commit=on` (durability preserved for audit/auth records)
- Memory cap: `256m`
- SQLAlchemy pool: `pool_size=2`, `max_overflow=3`, `pool_pre_ping=True`, `timezone=UTC`

## 2. Task 2 Foundation Entities (7 Tables Only)

No Task 3 portfolio accounting tables (`transactions`, `holdings`, `tax_lots`, `portfolio_snapshots`, `cas_imports`) exist in Task 2.

| Table | Purpose | Key Constraints / Indexes |
|---|---|---|
| `users` | Local owner & viewer profiles | Unique `email` index; `CHECK (role IN ('owner', 'viewer'))`; Argon2id `password_hash`; UTC timestamps |
| `user_settings` | Per-user base currency, timezone, risk profile, preferred local model | 1:1 unique `user_id` FK (`CASCADE`); `CHECK (char_length(base_currency) = 3)`; valid `risk_profile` check |
| `auth_sessions` | Server-side sessions | Stores **SHA-256 `refresh_token_hash` only** (unique index); active-session composite index `(user_id, revoked_at, expires_at)` |
| `broker_connections` | Read-only broker metadata | **`CHECK (access_mode = 'read_only')`**; Fernet-encrypted `secret_ref_encrypted` (never plaintext); unique `(user_id, broker_code, label)` |
| `data_providers` | Registry of market/NAV/CAS/macro providers | Seeded with 12 zero-cost/trial/manual providers; `category` & `circuit_state` checks; `rate_limit_rpm >= 0` |
| `audit_events` | Append-only SHA-256 hash-chained audit ledger | Unique `seq >= 1`, unique `event_hash`, 64-char hex checks, `BEFORE UPDATE OR DELETE` trigger (`trg_audit_events_append_only`) |
| `system_config` | Key-value runtime configuration | Supports `is_secret=true` storing Fernet ciphertext only; `autonomy_mode` locked to `recommendation_only` |

## 3. Migration Commands

Run from `backend/`:

```bash
# Apply all migrations
RIAAN_DATABASE_URL="postgresql+asyncpg://riaan_app:<pw>@127.0.0.1:5432/riaan_wealth" \
  ./.venv/bin/alembic upgrade head

# Check current revision
RIAAN_DATABASE_URL="postgresql+asyncpg://riaan_app:<pw>@127.0.0.1:5432/riaan_wealth" \
  ./.venv/bin/alembic current

# Roll back one revision (or `base` for full teardown)
RIAAN_DATABASE_URL="postgresql+asyncpg://riaan_app:<pw>@127.0.0.1:5432/riaan_wealth" \
  ./.venv/bin/alembic downgrade base

# Generate SQL offline without executing
./.venv/bin/alembic upgrade head --sql
```

## 4. Seeded Initial Data (`0001_initial_foundation`)

- **12 Data Providers:** `amfi_nav`, `mfapi`, `cams_cas`, `kfintech_cas`, `nsdl_cdsl_cas`, `groww_csv`, `groww_trial_readonly` (disabled by default until opted in), `nse_bhavcopy`, `yfinance`, `ccxt_public`, `fred` (disabled until key configured), `rbi_dbie`.
- **3 System Config Keys:** `autonomy_mode=recommendation_only`, `default_base_currency=INR`, `schema_phase=task_2_foundation`.

## 5. Transaction & Immutability Guarantees

- Every FastAPI request receives an explicit transaction via `get_db_session()`: auto-commits on success, auto-rolls back on any raised exception.
- `audit_events` appends serialize on `pg_advisory_xact_lock(724910202602)` so concurrent transactions never fork `seq` or `prev_event_hash`.
- `trg_audit_events_append_only` rejects any SQL `UPDATE` or `DELETE` on `audit_events` with an exception.
