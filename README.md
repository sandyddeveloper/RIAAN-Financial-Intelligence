<div align="center">

<img src="assets/logos/app-icon.svg" alt="RIAAN Wealth logo" width="140">

# RIAAN Wealth

**Your Personal AI Investment Intelligence**

Private. Read-only. Recommendation-only.

[![Backend CI](https://github.com/sandyddeveloper/RIAAN-Financial-Intelligence/actions/workflows/backend-ci.yml/badge.svg)](https://github.com/sandyddeveloper/RIAAN-Financial-Intelligence/actions/workflows/backend-ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-14253D)
![PostgreSQL 18](https://img.shields.io/badge/PostgreSQL-18-14253D)
![FastAPI](https://img.shields.io/badge/API-FastAPI-14253D)
[![License: MIT](https://img.shields.io/badge/License-MIT-B8955A)](LICENSE)

[Features](#features) · [Status](#project-status) · [Quick start](#quick-start) · [Documentation](#documentation)

<br>

<a href="assets/video/logo-intro.mp4">
  <img src="assets/gif/logo-intro.gif" alt="RIAAN Wealth intro animation" width="360">
</a>

<sub><a href="assets/video/logo-intro.mp4">Watch the intro in full resolution (MP4)</a></sub>

</div>

---

## Overview

RIAAN Wealth is a privacy-focused, AI-powered personal investment intelligence platform that helps you understand, monitor and manage your financial portfolio with confidence.

It is built to analyse stocks, mutual funds, ETFs, global markets and cryptocurrencies, and to deliver portfolio analytics, risk assessments and investment recommendations, with a locally hosted AI engine.

RIAAN never places orders. It gives you the research and clarity; you make the decisions.

## Features

- **AI investment intelligence:** specialist agents coordinated by an orchestrator, with an independent reviewer and an evidence trail.
- **Portfolio accounting:** weighted average cost, corporate actions, market valuation, return metrics and reconciliation.
- **Data import:** CSV and XLSX ingestion, plus manual and API price and FX entry.
- **Risk intelligence:** diversification, exposure and concentration.
- **Local or your own key:** run models locally with Ollama, or bring your own API key.
- **Privacy first:** you host the backend and database, and there is no browser web dashboard.

## Project status

| Area | Status |
|---|---|
| Backend, database and authentication | Available |
| Portfolio accounting engine | Available (FIFO tax lots and Indian STCG/LTCG pending) |
| File import and manual pricing | Available |
| AI core and specialist agents | In development |
| Live market data adapters and CAS PDF parsing | Planned |
| Quant research and backtesting | Planned |
| Native desktop application | Planned |
| Android companion | Planned |

See the [development roadmap](docs/architecture/RIAAN_DEVELOPMENT_ROADMAP.md) for details.

## Architecture

```mermaid
flowchart LR
    D["Desktop app<br/>(planned)"] --> API
    M["Android companion<br/>(planned)"] --> API
    API["FastAPI backend"] --> DB[("PostgreSQL 18")]
    API --> AI["AI core<br/>agents + reviewer"]
    AI --> L["Local model or<br/>your own API key"]
```

## Quick start

You need Docker with Compose v2.

```bash
git clone https://github.com/sandyddeveloper/RIAAN-Financial-Intelligence.git
cd RIAAN-Financial-Intelligence
cp .env.example .env
```

In `.env`, replace every `CHANGE_ME` value. The file shows how to generate the two secret keys. Then start the stack:

```bash
docker compose --env-file .env up -d --build
```

Apply the database migrations before first use, as described in the [backend setup guide](docs/BACKEND_SETUP.md). The API listens on `http://127.0.0.1:8000`, with a health check at `/api/v1/health`.

## Security

- Read-only by design: no order placement.
- Ports are bound to `127.0.0.1` only.
- Containers drop Linux capabilities, and the backend runs as a non-root user on a read-only filesystem.
- Audit logs are append-only and hash-chained.

More in [Security implementation](docs/SECURITY_IMPLEMENTATION.md).

## Documentation

| Guide | Contents |
|---|---|
| [Backend setup](docs/BACKEND_SETUP.md) | Installation and local development |
| [Database setup](docs/DATABASE_SETUP.md) | PostgreSQL and migrations |
| [API documentation](docs/API_DOCUMENTATION.md) | Endpoints |
| [System architecture](docs/architecture/RIAAN_SYSTEM_ARCHITECTURE.md) | How the parts fit together |
| [Brand assets](assets/README.md) | Logos, icons, animation and colours |

## Disclaimer

RIAAN Wealth provides information and recommendations for personal use. It is not financial advice, and you are responsible for your investment decisions.

## License

[MIT](LICENSE)

<div align="center">
<br>
<img src="assets/logos/mark.svg" alt="" width="48">
<br>
<b>Your Wealth. Your Intelligence. Your Decisions.</b>
</div>
