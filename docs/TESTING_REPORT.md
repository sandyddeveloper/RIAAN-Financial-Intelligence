# RIAAN Wealth — Testing & Verification Report (Task 2)

> **Execution Date:** 2026-12-27 (UTC)
> **Python Runtime:** `3.12.16` (`backend/.venv`)
> **Database Under Test:** Local Docker `postgres:16-alpine` (`127.0.0.1:5432`)
> **Network Policy:** Unit tests executed strictly offline via `pytest-socket` (`--disable-socket --allow-unix-socket`). Integration tests restricted to loopback (`--allow-hosts=127.0.0.1,::1`).

---

## 1. Executed Commands & Exact Results

| Check | Exact Command | Result | Duration |
|---|---|---|---|
| **Static Lint** | `./.venv/bin/ruff check app tests` | **PASS** (0 errors after `I001` import sort fix) | < 1s |
| **Unit Tests (Offline)** | `./.venv/bin/pytest -m unit --disable-socket --allow-unix-socket -v` | **42 passed, 0 failed** (13 integration deselected) | `0.55s` |
| **Alembic Migration** | `RIAAN_DATABASE_URL=... ./.venv/bin/alembic upgrade head` | **PASS** (`0001_initial_foundation`) | < 1s |
| **Integration Tests (PG16)** | `./.venv/bin/pytest -m integration --allow-hosts=127.0.0.1,::1 -v` | **13 passed, 0 failed** (42 unit deselected) | `6.35s` |
| **Docker Compose Build & Live Probe** | `docker compose up -d --build backend` + `curl /health` & `/ready` | **PASS** (`ok` / `ready`, `database: ok`, `redis: disabled`) | ~35s |

**Total Automated Tests:** **55 passed / 0 failed**

---

## 2. Test Coverage Summary

### Unit Suite (42 tests — zero network, zero database)
- `tests/unit/test_config.py` (8): safe defaults, Redis disabled, rejects `read_only_mode=False`, rejects `*` CORS, rejects non-`asyncpg` DB URL, rejects invalid Fernet key, rejects short JWT secret, rejects placeholder secrets/DB password in production.
- `tests/unit/test_security.py` (7): Argon2id hash/verify/min-length, JWT round-trip/tamper/expiry/`read_only: False` claim rejection, opaque refresh token SHA-256 hashing, Host header normalization.
- `tests/unit/test_redaction.py` (3): scrubs Bearer, JWT, DB URL passwords, inline passwords, Indian PAN, Aadhaar, NSDL BOID, cards, nested dicts, and JSON log formatter fields.
- `tests/unit/test_crypto_rate_limit.py` (4): Fernet round-trip & wrong-key rejection, empty secret guard, reference masking, sliding-window rate limiter isolation & reset.
- `tests/unit/test_forbidden_operations.py` (15): 12 parametrized forbidden financial operations (`place_order`, `cancel_order`, `modify_order`, `buy_order`, `sell_order`, `purchase_mf`, `redeem_mf`, `create_sip`, `cancel_sip`, `withdraw_funds`, `transfer_funds`, `modify_broker_account`), capability allowlist check, OpenAPI schema scan confirming zero forbidden routes/operation IDs, ORM metadata confirming **exactly 7 Task 2 foundation tables and zero Task 3 accounting tables**.
- `tests/unit/test_responses_middleware.py` (5): standardized `ApiResponse` + `request_id` + security headers, DNS-rebinding Host rejection (`400`), unhandled exception sanitization (no traceback/secret leak), domain error PII redaction, rate-limit `429`.

### Integration Suite (13 tests — real PostgreSQL 16)
- `tests/integration/test_startup_health.py` (1): live `/health` and `/ready` verifying `database: ok`, `redis: disabled`.
- `tests/integration/test_migrations.py` (3): `alembic downgrade base` → empty schema → `upgrade head` → exact 7 tables + 12 seeded providers; DB `CHECK (access_mode = 'read_only')` rejects `'trade_write'`; DB trigger `trg_audit_events_append_only` rejects SQL `UPDATE` & `DELETE`.
- `tests/integration/test_auth_sessions.py` (2): single-use owner bootstrap (`409` on second call), login success/failure, `/auth/me`, refresh token rotation (old token replay rejected `401`), session listing, logout immediately revoking active access & refresh tokens.
- `tests/integration/test_authorization_readonly.py` (3): unauthenticated `401` on all protected routes, `viewer` RBAC blocked (`403`) from owner-only endpoints, `place_order` capability blocked (`403`), `autonomy_mode` mutation blocked (`403`), nonexistent order/trade/MF/SIP routes return `404`.
- `tests/integration/test_audit_chain.py` (3): 10 concurrent `asyncio.gather` audit appends maintain unbroken `seq` & valid SHA-256 chain (and redact passwords); simulated out-of-band DB payload tampering detected cleanly (`valid: False`, `broken_seq: 1`); `/audit/events` & `/audit/verify` APIs pass.
- `tests/integration/test_foundation_crud.py` (1): `UserSettings` GET/PUT, `BrokerConnection` encrypts `secret_ref` in DB (never returned), `DataProvider` list/toggle (12 seeded rows), `SystemConfig` encrypts secret in DB and returns `[REDACTED]`, `/system/info` confirms `redis_enabled: false` & `ai_engine_loaded: false`.

---

## 3. Actual Measured Resource Usage

Measured live via `docker stats --no-stream` while both containers served HTTP probes:

| Container | CPU % (Idle) | RAM Usage / Cap | RAM % of Cap | PIDs | Image Size |
|---|---|---|---|---|---|
| `riaan-postgres` (`postgres:16-alpine`) | `0.09%` | **`23.89 MiB` / `256 MiB`** | `9.33%` | `7` | `435 MB` |
| `riaan-backend` (FastAPI + uvicorn, 1 worker) | `0.31%` | **`63.83 MiB` / `256 MiB`** | `24.93%` | `3` | `287 MB` |
| **Combined Stack** | **`0.40%`** | **`87.72 MiB` / `512 MiB`** | — | **`10`** | `722 MB` |

Local development footprint: `backend/.venv` = **`110 MB`**, `backend/app` = **`468 KB`**.

---

## 4. Notable Note on Offline Async Testing

`pytest-socket` `--disable-socket` blocks `socket.socketpair()`, which Python's `asyncio` Unix event loop requires internally. Offline async unit tests therefore run with `--disable-socket --allow-unix-socket`, which blocks all TCP/UDP/external network sockets while permitting local event-loop self-pipes.
