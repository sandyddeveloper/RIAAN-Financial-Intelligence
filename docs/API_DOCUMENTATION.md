# RIAAN Wealth — API Documentation (v1, Task 2)

> **Base Prefix:** `/api/v1`
> **Autonomy Mode:** Strictly **recommendation-only** (`read_only: true` in every response `meta` block and `X-RIAAN-Mode: recommendation-only` header).
> **Interactive OpenAPI Docs (non-production):** `/api/v1/docs` | `/api/v1/openapi.json`

## 1. Standardised Response Envelopes

### Success (`ApiResponse`)
```json
{
  "success": true,
  "data": { ... },
  "meta": {
    "timestamp": "2026-12-27T05:30:00.000000+00:00",
    "request_id": "req-abc123",
    "read_only": true
  },
  "pagination": null
}
```
Paginated endpoints populate `"pagination": {"total": 12, "limit": 50, "offset": 0}`.

### Error (`ErrorResponse`)
```json
{
  "success": false,
  "error": {
    "code": "READ_ONLY_POLICY_VIOLATION",
    "message": "Operation 'place_order' is prohibited by RIAAN's recommendation-only policy.",
    "details": null
  },
  "meta": {
    "timestamp": "2026-12-27T05:30:00.000000+00:00",
    "request_id": "req-abc123",
    "read_only": true
  }
}
```

## 2. Endpoint Reference

| Method | Path | Auth | Description |
|---|---|---|---|
| `GET` | `/api/v1/health` | Public | Fast process liveness probe (no DB call; rate-limit exempt). |
| `GET` | `/api/v1/ready` | Public | Readiness check (`database`: `ok`/`unreachable`, `redis`: `disabled`). Returns `503` if DB unreachable. |
| `POST` | `/api/v1/auth/bootstrap` | Public *(once only)* | Creates the initial `owner` account. Returns `409 Conflict` once any user exists. |
| `POST` | `/api/v1/auth/login` | Public *(rate-limited)* | Verifies Argon2id password; returns access JWT + opaque refresh token (also sets `HttpOnly`, `SameSite=Strict` cookie). |
| `POST` | `/api/v1/auth/refresh` | Refresh token/cookie | Rotates refresh token once; old tokens fail closed (`401`). |
| `POST` | `/api/v1/auth/logout` | Bearer JWT | Revokes active session immediately & clears refresh cookie. |
| `GET` | `/api/v1/auth/me` | Bearer JWT | Returns authenticated user profile. |
| `GET` | `/api/v1/auth/sessions` | Bearer JWT | Lists caller's server-side sessions (never exposes token hashes). |
| `DELETE` | `/api/v1/auth/sessions/{id}` | Bearer JWT | Revokes a specific session owned by caller. |
| `GET` | `/api/v1/settings` | Bearer JWT | Fetches user settings (`base_currency`, `timezone`, `risk_profile`, `preferred_local_model`, `preferences`). |
| `PUT` | `/api/v1/settings` | Bearer JWT | Updates caller settings (audited). |
| `GET` | `/api/v1/connections` | Bearer JWT | Lists read-only broker connection metadata (`has_secret_ref` boolean only — never secret value). |
| `POST` | `/api/v1/connections` | **Owner** | Registers read-only broker metadata. Rejects any non-allowlisted / write capability (`403 READ_ONLY_POLICY_VIOLATION`). |
| `DELETE` | `/api/v1/connections/{id}` | **Owner** | Removes broker connection metadata (audited). |
| `GET` | `/api/v1/providers` | Bearer JWT | Lists registered data providers and health status. |
| `PATCH` | `/api/v1/providers/{code}` | **Owner** | Enables/disables provider. Blocks enabling `paid` providers (`403`). |
| `GET` | `/api/v1/audit/events` | **Owner** | Paginated list of append-only audit events (`limit`, `offset`, optional `event_type`). |
| `GET` | `/api/v1/audit/verify` | **Owner** | Recomputes SHA-256 hash chain end-to-end and reports `valid`, `total_events`, `broken_seq`. |
| `GET` | `/api/v1/system/info` | **Owner** | Safe runtime flags (`autonomy_mode`, `redis_enabled`, `db_pool_size`, `ai_engine_loaded: false`). |
| `GET` | `/api/v1/system/config` | **Owner** | Lists system config entries (`is_secret=true` values always returned as `[REDACTED]`). |
| `PUT` | `/api/v1/system/config` | **Owner** | Upserts config (encrypts secrets with Fernet before DB write; blocks mutating `autonomy_mode`). |

## 3. Explicitly Absent Endpoints

No endpoints exist (and automated OpenAPI tests forbid adding any) for:
- Buying, selling, modifying, or cancelling orders.
- Purchasing or redeeming mutual funds.
- Creating, modifying, or cancelling SIP mandates.
- Withdrawing or transferring money.
- Modifying broker account settings.
