# RIAAN Wealth — Security Implementation Report (Task 2)

## 1. Controls Implemented & Verified

| Control Area | Implementation | File(s) |
|---|---|---|
| **Password Hashing** | Argon2id (`time_cost=2`, `memory_cost=32 MiB`, `parallelism=1`) — tuned for CPU-only low-RAM hosts with automatic rehash check. Min length 10 chars. | `app/core/security.py` |
| **Token & Session Security** | Short-lived HS256 JWT access tokens (`15m`, `read_only: true` claim, bound to DB session ID `sid`). Opaque 48-byte refresh tokens stored **only as SHA-256 hashes** in `auth_sessions`. **Transport separation (Task 2.2):** cookie flow (`/api/v1/auth/*`) uses `HttpOnly`, `Secure` (prod), `SameSite=Strict` cookie scoped to `/api/v1/auth` and **never exposes `refresh_token` in JSON**; native desktop/mobile flow (`/api/v1/auth/native/*`) returns `refresh_token` strictly in JSON with **no cookies set**, requiring OS-protected secure storage on client devices. Single-use rotation uses PostgreSQL row locking (`FOR UPDATE`); logout revokes session server-side immediately. | `app/core/security.py`, `app/services/auth_service.py`, `app/api/v1/auth.py`, `app/api/deps.py` |
| **Single-Owner Bootstrap** | `/api/v1/auth/bootstrap` and `/api/v1/auth/native/bootstrap` serialize on PostgreSQL transaction advisory lock `pg_advisory_xact_lock(724910202601)` and create the owner account **only when zero users exist**; subsequent attempts return `409`. | `app/services/auth_service.py` |
| **RBAC / Authorization** | `get_auth_context` requires active session + active user; `require_owner` restricts audit logs, broker metadata writes, provider toggles, and system config to `role == 'owner'`. | `app/api/deps.py` |
| **Secrets Encryption at Rest** | Fernet authenticated symmetric encryption (`SecretCipher`, AES-128-CBC + HMAC-SHA256) encrypts `broker_connections.secret_ref_encrypted` and `system_config.value_text` (`is_secret=true`). Plaintext secrets are **never** stored or returned by any endpoint. | `app/core/crypto.py`, `app/services/foundation_service.py` |
| **Log & Audit Redaction** | Recursive key + regex scrubber strips passwords, API keys, Bearer/JWT tokens, DB URL credentials, **Indian PAN**, **Aadhaar**, **NSDL BOID**, and payment cards from JSON/text logs, error messages, and `audit_events.action_metadata`. | `app/core/logging.py` |
| **DNS-Rebinding & CORS Guards** | Explicit `Host` header allowlist (rejects unknown hosts with `400 INVALID_HOST`). `cors_origins` defaults empty and `CORSMiddleware` is omitted unless configured; wildcard `*` fails startup validation; production requires `https://` CORS origins if any are set. | `app/config/settings.py`, `app/main.py`, `app/core/middleware.py` |
| **Security Headers** | Sets `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, `Permissions-Policy`, and `X-RIAAN-Mode: recommendation-only`. | `app/core/middleware.py` |
| **Rate Limiting** | Bounded in-memory sliding-window limiter (`auth` bucket covers both cookie and `/auth/native/*` bootstrap/login/refresh/logout routes; returns `429` + `Retry-After: 60`). Zero Redis dependency. | `app/core/rate_limit.py`, `app/core/middleware.py` |
| **Centralised Error Handling** | Unhandled exceptions log safely (redacted) and return generic `INTERNAL_ERROR` — never tracebacks, SQL, or secret values. | `app/core/exceptions.py` |
| **Append-Only Hash-Chained Audit Log** | Every security/config/auth action chains `SHA256(canonical_json)` with `seq` and `prev_event_hash`, serialized by PostgreSQL `pg_advisory_xact_lock(724910202602)`, and protected by trigger `trg_audit_events_append_only` blocking SQL `UPDATE`/`DELETE`. | `app/core/audit.py`, `0001_initial_foundation.py` |
| **Strict Read-Only Policy** | Enforced at (1) Settings (`read_only_mode` locked `True`), (2) JWT (`read_only: True`), (3) OpenAPI contract test (zero forbidden routes/operation IDs), (4) Service allowlist (`ALLOWED_READ_ONLY_CAPABILITIES`, blocks paid providers & `autonomy_mode` mutation), (5) DB `CHECK (access_mode = 'read_only')`. | `app/core/security.py`, `app/db/models/connections.py`, `tests/unit/test_forbidden_operations.py` |
| **Container Hardening** | Non-root user (`riaan`), `cap_drop: [ALL]`, `no-new-privileges:true`, read-only backend filesystem (`tmpfs: /tmp`), loopback-only port bindings, **no writable `.env` bind mount**. | `docker/Dockerfile.backend`, `docker-compose.yml` |

## 2. Fail-Closed Production Checks

When `RIAAN_ENV=production` (now the **default** when `RIAAN_ENV` is omitted):
- OpenAPI `/docs`, `/redoc`, and `/openapi.json` are disabled.
- `cookie_secure=True` and `cookie_samesite="strict"` are **mandatory** (startup and runtime guard fail closed).
- `rate_limit_enabled=True`, `db_echo=False`, `log_level != "DEBUG"`, no `"testserver"` or `"*"` in `allowed_hosts`, and `https://` required on any configured CORS origins.
- Placeholder `RIAAN_JWT_SECRET_KEY` or DB passwords `< 12` chars / containing placeholders fail startup immediately.

## 3. Native Client Token Storage Requirements

Native desktop and mobile companion apps **must** persist `refresh_token` exclusively in OS-protected secure storage:
- **macOS:** Keychain Services
- **Windows:** Credential Manager / DPAPI
- **Linux:** Secret Service (`libsecret` / KWallet)
- **iOS:** Keychain (`kSecAttrAccessibleWhenUnlockedThisDeviceOnly`)
- **Android:** Android Keystore / EncryptedSharedPreferences

Access tokens remain short-lived (`15m`) and should stay in memory only. On logout, the client calls `POST /api/v1/auth/native/logout` **and** wipes the stored refresh token from OS secure storage.

## 4. Known Security Limitations (Deferred to Later Tasks)

- **Rejected-auth audit & inactive-user revocation rollback:** When `bootstrap_owner()` or `refresh_session()` raises `ConflictError` / `AuthenticationError`, `get_db_session()` rolls back the request transaction — rolling back `auth.bootstrap_rejected`, `auth.refresh_invalid`, `auth.refresh_rejected`, and the in-request `user_inactive` revocation update (no token is issued and no replay is permitted, but persisting those security events in a separate short transaction is recommended in a follow-up hardening pass).
- **In-memory rate limiter:** Resets on backend restart; acceptable for single-process local deployment (Redis backend remains optional).
- **Master key placement:** Supplied via environment in Task 2; OS keyring (`keyring` package) integration can be layered in during Task 4/10 when real external tokens (if ever opted in) are used.
- **No MFA / Passkey yet:** Single-owner password + Argon2id + private VPN is appropriate for local MVP; TOTP optional in Task 10.

## 5. Reverse-Proxy & Web-Server Access-Log Requirements (CAS PDFs)

- `POST /api/v1/portfolios/{portfolio_id}/imports/{import_id}/parse` accepts a transient `X-PDF-Password` header for password-protected CAS PDFs; `POST /imports` (upload) rejects this header.
- While `app/core/logging.py` redacts `x-pdf-password` in application logs, **all reverse proxies, ingress controllers, and web-server access logs (e.g., Nginx, Caddy, Traefik, Uvicorn/Gunicorn access logs) MUST be configured to exclude or redact the `X-PDF-Password` request header** so the PDF password is never written to infrastructure access logs.
- In-process Python string cleanup (`del`) is best-effort reference clearing only and does not guarantee secure memory erasure.
