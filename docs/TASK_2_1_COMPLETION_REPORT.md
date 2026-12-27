# RIAAN Wealth — Task 2.1 Security Hardening Completion Report

> **Task:** Task 2.1 Security Hardening (review & harden Task 2; no redesign; no Task 3 code)
> **Date Completed:** 2026-12-27 (UTC)
> **Status:** **Complete — Waiting for User Approval (Do NOT start Task 3 automatically)**
> **Task 3 Scope Check:** Verified **exact 7 foundation tables only** (`users`, `user_settings`, `auth_sessions`, `broker_connections`, `data_providers`, `audit_events`, `system_config`). Zero portfolio accounting tables, transaction models, holdings models, or financial calculation logic added.

---

## 1. Security Fixes Applied

### 1.1 Concurrent Initial-Owner Bootstrap Protection
- **Issue found:** `bootstrap_owner()` checked `SELECT count(id) FROM users` without a database-level lock, allowing concurrent requests to race and create multiple `owner` accounts.
- **Fix (`backend/app/services/auth_service.py`):** Added transaction-level PostgreSQL advisory lock `SELECT pg_advisory_xact_lock(724910202601)` (`_BOOTSTRAP_LOCK_KEY`, distinct from audit lock `724910202602` and always acquired *before* any audit append to prevent deadlocks).
- **Verified:** `test_concurrent_bootstrap_allows_only_one_owner` launched 6 simultaneous `bootstrap_owner()` calls across separate DB sessions → strictly **1 succeeded (`created`)**, **5 raised `ConflictError` (`conflict`)**, and `SELECT count(*) FROM users == 1`.

### 1.2 Enforced Secure Authentication Cookies in Production
- **Issue found:** `Settings.cookie_secure` defaulted to `False` even when `env == "production"`, and `logout` called `delete_cookie()` without explicit `httponly`, `secure`, and `samesite` attributes.
- **Fix:**
  - `backend/app/config/settings.py`: Defaulted `cookie_secure = True` and added `cookie_samesite: Literal["strict", "lax"] = "strict"`. In `production`, startup fails closed unless `cookie_secure is True` and `cookie_samesite == "strict"`.
  - `backend/app/api/v1/auth.py`: Added `_cookie_security_params()` runtime fail-closed guard and `_clear_refresh_cookie()` so `/bootstrap`, `/login`, `/refresh`, and `/logout` all consistently enforce `HttpOnly`, `Secure`, and `SameSite=strict`. Also updated default `client_label` from `"web"` to `"desktop"`.
  - `docker-compose.yml` & `.env.example`: Changed `RIAAN_COOKIE_SECURE` default from `false` to `true` and added `RIAAN_COOKIE_SAMESITE=strict`.
- **Verified:** `test_production_auth_cookies_enforce_secure_httponly_samesite` verified `Set-Cookie` on bootstrap, login, refresh, AND logout all include `httponly`, `secure`, and `samesite=strict`; `test_cookie_runtime_guard_fails_closed_if_mutated_in_production` verified runtime tampering fails closed.

### 1.3 Production Configuration Hardening (Eliminating Silent Weak Defaults)
- **Issues found & fixed:**
  - `backend/app/config/settings.py`:
    - `env` now defaults to **`"production"`** (fails closed if `RIAAN_ENV` is omitted).
    - `cors_origins` now defaults to **`""`** (no browser dashboard origins enabled by default).
    - `allowed_hosts` default dropped `"testserver"` (kept `"localhost,127.0.0.1,::1"`).
    - Expanded placeholder markers (`CHANGE_ME`, `CHANGEME`, `EXAMPLE`, `REPLACE_ME`, `TODO`, `LOCAL_DEV`, `DEFAULT_SECRET`, `YOUR_`).
    - Added production invariants rejecting: `cookie_secure=False`, `cookie_samesite != "strict"`, `rate_limit_enabled=False`, `db_echo=True`, `log_level="DEBUG"`, `"testserver"` in `allowed_hosts`, wildcard `"*"` in `allowed_hosts`, non-`https://` CORS origins, and DB passwords `< 12` chars or containing placeholders (parsed cleanly via `urlsplit`).
  - `backend/app/main.py`: Only mounts `CORSMiddleware` when `cors_origins_list` is non-empty.
  - `docker-compose.yml`: Replaced silent fallback `POSTGRES_PASSWORD:-riaan_local_dev_pw_change_me` and blank `RIAAN_JWT_SECRET_KEY` / `RIAAN_ENCRYPTION_MASTER_KEY` with fail-fast `:?` required checks; cleared default `RIAAN_CORS_ORIGINS`; defaulted `RIAAN_COOKIE_SECURE=true`, `RIAAN_COOKIE_SAMESITE=strict`, `RIAAN_RATE_LIMIT_ENABLED=true`, `RIAAN_DB_ECHO=false`, `RIAAN_LOG_LEVEL=INFO`.
  - `.env.example`: Updated to match secure defaults (`RIAAN_COOKIE_SECURE=true`, `RIAAN_COOKIE_SAMESITE=strict`, empty `RIAAN_CORS_ORIGINS`, no `testserver`).
  - `backend/app/__init__.py` & `settings.py`: Version bumped to `0.2.1`.

### 1.4 README Product Direction Update
- Updated `README.md` to reflect the approved product direction: **local Python backend**, **desktop application**, and **mobile companion** — explicitly stating **no browser-based web dashboard**.

---

## 2. Files Changed & Added

### Modified
- `README.md`
- `.env.example`
- `docker-compose.yml`
- `backend/app/__init__.py`
- `backend/app/config/settings.py`
- `backend/app/main.py`
- `backend/app/services/auth_service.py`
- `backend/app/api/v1/auth.py`
- `backend/tests/conftest.py`
- `backend/tests/unit/test_config.py`
- `backend/tests/integration/test_auth_sessions.py`

### Added
- `docs/TASK_2_1_COMPLETION_REPORT.md`

---

## 3. Exact Test & Verification Results (2026-12-27 UTC)

| Check | Exact Command | Result | Duration |
|---|---|---|---|
| **Static Lint** | `./backend/.venv/bin/ruff check backend/app backend/tests` | **PASS** (`All checks passed!`) | < 1s |
| **Unit Tests (Offline)** | `./backend/.venv/bin/pytest backend/tests -m unit --disable-socket --allow-unix-socket -v` | **55 passed, 0 failed** (15 deselected) | `0.60s` |
| **Alembic Migration** | `RIAAN_DATABASE_URL=... ./.venv/bin/alembic upgrade head` *(from `backend/`)* | **PASS** | < 1s |
| **Integration Tests (PG16)** | `./.venv/bin/pytest -m integration --allow-hosts=127.0.0.1,::1 -v` *(from `backend/`)* | **15 passed, 0 failed** (55 deselected) | `7.16s` |
| **Compose Secret Enforcement** | `docker compose -f ../docker-compose.yml config` *(with unset secrets)* | **PASS** (rejected missing required vars) | < 1s |

**Total Automated Tests:** **70 passed, 0 failed** *(up from 55 in Task 2: +13 unit tests, +2 integration tests)*.

### New Regression Tests Added
- `test_omitted_env_fails_closed_to_production_defaults`
- `test_production_rejects_weakened_security_settings` *(10 parametrized cases)*
- `test_cookie_runtime_guard_fails_closed_if_mutated_in_production`
- `test_cors_middleware_omitted_when_no_origins_configured`
- `test_concurrent_bootstrap_allows_only_one_owner` *(6 simultaneous callers against PG16)*
- `test_production_auth_cookies_enforce_secure_httponly_samesite` *(bootstrap, login, refresh, logout)*

---

## 4. Minor Observations / Next Notes

- **Rejected bootstrap audit persistence:** In `bootstrap_owner()`, raising `ConflictError` causes `get_db_session()` to roll back the request transaction, which also rolls back the `auth.bootstrap_rejected` audit row. Security enforcement (strictly 1 owner) is unaffected; persisting failed security audit events in a separate short transaction can be handled cleanly without redesigning the session layer if desired later.
- **No `frontend/` or Task 3 code touched:** Kept strictly within Task 2.1 scope.

**Stopped after Task 2.1 — waiting for your approval before starting Task 3.**
