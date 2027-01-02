# RIAAN Wealth — Backend Setup Guide (Task 2)

> **Runtime:** Python 3.12 | FastAPI modular monolith | PostgreSQL 18 (`asyncpg`) | Redis **optional & disabled by default**

## 1. Prerequisites

- Python `3.12+` (or `uv`)
- Docker Engine & Compose v2 (recommended for PostgreSQL 18)

## 2. Environment Configuration

Copy the template environment file and generate strong local secrets (never commit `.env`):

```bash
cp .env.example .env

# Generate JWT secret (48 random bytes, URL-safe):
python3 -c "import secrets; print(secrets.token_urlsafe(48))"

# Generate Fernet encryption master key:
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### Key Environment Variables

| Variable | Default | Required | Purpose |
|---|---|---|---|
| `RIAAN_ENV` | `development` | No | `development` \| `testing` \| `production` (fails closed on placeholder secrets in `production`). |
| `RIAAN_DATABASE_URL` | — | **Yes** | Must use `postgresql+asyncpg://...`. |
| `RIAAN_JWT_SECRET_KEY` | — | **Yes** | Min 32 chars; signs short-lived access JWTs. |
| `RIAAN_ENCRYPTION_MASTER_KEY` | — | **Yes** | Valid URL-safe base64 32-byte Fernet key for encrypted DB values. |
| `RIAAN_READ_ONLY_MODE` | `true` | No | Immutable — setting `false` fails startup validation. |
| `RIAAN_ACCESS_TOKEN_EXPIRE_MINUTES` | `15` | No | Access JWT lifetime (1–60 min). |
| `RIAAN_REFRESH_TOKEN_EXPIRE_DAYS` | `7` | No | Server-side session/refresh token lifetime (1–30 days). |
| `RIAAN_COOKIE_SECURE` | `false` | No | Set `true` behind HTTPS/Tailscale TLS. |
| `RIAAN_ALLOWED_HOSTS` | `localhost,127.0.0.1,::1,testserver` | No | DNS-rebinding Host header allowlist. |
| `RIAAN_CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173` | No | Explicit CORS origins (`*` rejected). |
| `RIAAN_DB_POOL_SIZE` | `2` | No | Lean single-user SQLAlchemy pool size. |
| `RIAAN_DB_MAX_OVERFLOW` | `3` | No | Max burst connections above `pool_size`. |
| `RIAAN_RATE_LIMIT_ENABLED` | `true` | No | In-memory sliding-window rate limiter. |
| `RIAAN_REDIS_ENABLED` | `false` | No | **Optional & disabled by default.** |

> **Upgrading from PostgreSQL 16:** Compose now uses a new volume, `riaan-pgdata18`, so the database starts empty. The old `riaan-pgdata` volume is left untouched. To keep old data, dump it with `pg_dump` from a PostgreSQL 16 container and restore it into the new one.

## 3. Local Development Run

```bash
# 1. Start PostgreSQL 18 (low-RAM config, loopback-only)
POSTGRES_PASSWORD=your_strong_pw docker compose up -d postgres

# 2. Install lean dependencies in backend/.venv
uv venv backend/.venv --python 3.12
uv pip install --python backend/.venv/bin/python -e "./backend[dev]"

# 3. Apply database migrations
cd backend  # (or run from repo root with Cwd=backend)
RIAAN_DATABASE_URL="postgresql+asyncpg://riaan_app:your_strong_pw@127.0.0.1:5432/riaan_wealth" \
  ./.venv/bin/alembic upgrade head

# 4. Run single-worker FastAPI backend
RIAAN_DATABASE_URL="postgresql+asyncpg://riaan_app:your_strong_pw@127.0.0.1:5432/riaan_wealth" \
RIAAN_JWT_SECRET_KEY="<generated>" \
RIAAN_ENCRYPTION_MASTER_KEY="<generated>" \
  ./.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1 --no-server-header
```

## 4. Hardened Docker Compose Run

```bash
# Default (PostgreSQL + Backend only; NO Redis, NO Ollama)
docker compose --env-file .env up -d --build

# Optional Redis profile (disabled by default)
docker compose --env-file .env --profile redis up -d
```

Containers run non-root with `cap_drop: [ALL]`, `no-new-privileges:true`, read-only backend rootfs (`tmpfs: /tmp`), loopback-only port bindings (`127.0.0.1`), and strict memory/CPU caps (`256m` Postgres, `256m` Backend).

## 5. No AI / Worker Overhead in Task 2

- Ollama is **not** loaded.
- Multi-agent orchestration is **not** initialized.
- Celery is **not** installed.
- Redis is **not** required or running by default.
