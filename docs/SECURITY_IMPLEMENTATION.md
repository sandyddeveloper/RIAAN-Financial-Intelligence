# RIAAN Wealth — Security Implementation Report (Task 2)

## 1. Controls Implemented & Verified

| Control Area | Implementation | File(s) |
|---|---|---|
| **Password Hashing** | Argon2id (`time_cost=2`, `memory_cost=32 MiB`, `parallelism=1`) — tuned for CPU-only low-RAM hosts with automatic rehash check. Min length 10 chars. | `app/core/security.py` |
| **Token & Session Security** | Short-lived HS256 JWT access tokens (`15m`, `read_only: true` claim, bound to DB session ID `sid`). Opaque 48-byte refresh tokens stored **only as SHA-256 hashes** in `auth_sessions`. Single-use refresh rotation blocks replay; logout revokes session server-side immediately. Refresh cookie uses `HttpOnly`, `SameSite=Strict`, scoped to `/api/v1/auth`. | `app/core/security.py`, `app/services/auth_service.py`, `app/api/deps.py` |
| **Single-Owner Bootstrap** | `/api/v1/auth/bootstrap` creates the owner account **only when zero users exist**; subsequent attempts return `409` and emit a `security` audit event. | `app/services/auth_service.py` |
| **RBAC / Authorization** | `get_auth_context` requires active session + active user; `require_owner` restricts audit logs, broker metadata writes, provider toggles, and system config to `role == 'owner'`. | `app/api/deps.py` |
| **Secrets Encryption at Rest** | Fernet authenticated symmetric encryption (`SecretCipher`, AES-128-CBC + HMAC-SHA256) encrypts `broker_connections.secret_ref_encrypted` and `system_config.value_text` (`is_secret=true`). Plaintext secrets are **never** stored or returned by any endpoint. | `app/core/crypto.py`, `app/services/foundation_service.py` |
| **Log & Audit Redaction** | Recursive key + regex scrubber strips passwords, API keys, Bearer/JWT tokens, DB URL credentials, **Indian PAN**, **Aadhaar**, **NSDL BOID**, and payment cards from JSON/text logs, error messages, and `audit_events.action_metadata`. | `app/core/logging.py` |
| **DNS-Rebinding & CORS Guards** | Explicit `Host` header allowlist (rejects unknown hosts with `400 INVALID_HOST`). Wildcard `*` CORS origins fail startup validation. | `app/config/settings.py`, `app/core/middleware.py` |
| **Security Headers** | Sets `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, `Permissions-Policy`, and `X-RIAAN-Mode: recommendation-only`. | `app/core/middleware.py` |
| **Rate Limiting** | Bounded in-memory sliding-window limiter (`auth` bucket stricter than general `api` bucket; returns `429` + `Retry-After: 60`). Zero Redis dependency. | `app/core/rate_limit.py`, `app/core/middleware.py` |
| **Centralised Error Handling** | Unhandled exceptions log safely (redacted) and return generic `INTERNAL_ERROR` — never tracebacks, SQL, or secret values. | `app/core/exceptions.py` |
| **Append-Only Hash-Chained Audit Log** | Every security/config/auth action chains `SHA256(canonical_json)` with `seq` and `prev_event_hash`, serialized by PostgreSQL `pg_advisory_xact_lock`, and protected by trigger `trg_audit_events_append_only` blocking SQL `UPDATE`/`DELETE`. | `app/core/audit.py`, `0001_initial_foundation.py` |
| **Strict Read-Only Policy** | Enforced at (1) Settings (`read_only_mode` locked `True`), (2) JWT (`read_only: True`), (3) OpenAPI contract test (zero forbidden routes/operation IDs), (4) Service allowlist (`ALLOWED_READ_ONLY_CAPABILITIES`, blocks paid providers & `autonomy_mode` mutation), (5) DB `CHECK (access_mode = 'read_only')`. | `app/core/security.py`, `app/db/models/connections.py`, `tests/unit/test_forbidden_operations.py` |
| **Container Hardening** | Non-root user (`riaan`), `cap_drop: [ALL]`, `no-new-privileges:true`, read-only backend filesystem (`tmpfs: /tmp`), loopback-only port bindings, **no writable `.env` bind mount**. | `docker/Dockerfile.backend`, `docker-compose.yml` |

## 2. Fail-Closed Production Checks

When `RIAAN_ENV=production`:
- OpenAPI `/docs`, `/redoc`, and `/openapi.json` are disabled.
- Placeholder `RIAAN_JWT_SECRET_KEY` (`CHANGE_ME`, etc.) or `change_me` DB passwords fail startup immediately.
- Recommend enabling `RIAAN_COOKIE_SECURE=true` behind local TLS / Tailscale HTTPS.

## 3. Known Security Limitations (Deferred to Later Tasks)

- **In-memory rate limiter:** Resets on backend restart; acceptable for single-process local deployment (Redis backend remains optional).
- **Master key placement:** Supplied via environment in Task 2; OS keyring (`keyring` package) integration can be layered in during Task 4/10 when real external tokens (if ever opted in) are used.
- **No MFA / Passkey yet:** Single-owner password + Argon2id + private VPN is appropriate for local MVP; TOTP optional in Task 10.
