# Centsibility

[![CI](https://github.com/fishteen-com/centsibility/actions/workflows/ci-cd.yml/badge.svg)](https://github.com/fishteen-com/centsibility/actions/workflows/ci-cd.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)
[![Docker](https://img.shields.io/badge/docker-ghcr.io-2496ED.svg)](https://github.com/fishteen-com/centsibility/pkgs/container/centsibility)

Self-hosted, privacy-first US retirement withdrawal planner and tax-lot optimizer backed by local SQLite. Import Fidelity, Vanguard, or Schwab CSVs to run exact-`Decimal` tax simulations, model ACA/IRMAA cliffs, and generate lot-by-lot withdrawal trade tickets—with no cloud accounts or bank aggregators.

> **Disclaimer:** Educational planning software only, not tax, legal, or financial advice. US tax rules only.

## Screenshots

*Built-in synthetic FIRE demo household (try it with one click, or launch with `DEMO_READONLY=true`).*

| Plan Overview | Withdrawals & Audit Ledger |
| :---: | :---: |
| ![Plan Overview](docs/screenshots/plan-overview.png) | ![Withdrawals and Audit Ledger](docs/screenshots/withdrawals.png) |

| Shiller & Monte Carlo Simulations | Portfolio & Tax Lots |
| :---: | :---: |
| ![Simulations](docs/screenshots/simulations.png) | ![Portfolio](docs/screenshots/portfolio.png) |

## Features

- **Lot-Level Trade Tickets:** Import Fidelity, Vanguard, or Schwab tax-lot CSVs for actionable sell lists with holding-period checks, wash-sale alerts, and tax/ACA-aware lot selection.
- **US Multi-State Tax Engine:** Exact-`Decimal` 2026 Federal + 51 state/DC profiles, stacked LTCG/qualified dividends, NIIT, Social Security taxation, SECURE 2.0 RMDs, and Medicare IRMAA.
- **ACA & Early Retirement:** 400% FPL cliff and 8.5% cap toggle, CSR tiers, Roth conversion ladders, Rule of 55, and 72(t) SEPP.
- **Simulations:** Deterministic audit ledger, 1871+ Shiller rolling backtests with Guyton-Klinger guardrails, correlated NumPy Monte Carlo, and real estate / home-sale what-ifs.
- **Optional Spending Tracker:** Bank and credit-card CSV import (or optional read-only Actual Budget companion) with categorization rules, splits, and YoY reporting.
- **Local & Hardened:** Argon2id auth, CSRF/Origin checks, strict zero-CDN CSP, read-only non-root container, SQLite storage, and JSON/`.xlsx` export.

*No Plaid/live bank sync. Opt-in price refreshes send public ticker symbols only—never balances or quantities.*

## Quick Start

```bash
docker run -d --name centsibility \
  -p 127.0.0.1:8000:8000 \
  -e SECURE_COOKIES=false \
  -v centsibility_data:/data/app \
  ghcr.io/fishteen-com/centsibility:latest
```

1. Open `http://127.0.0.1:8000` and create your passphrase.
2. Click **Try with Sample Household** to explore the demo, or follow the 4-step Setup checklist.

For production behind HTTPS (reverse proxy, `SECURE_COOKIES=true`, `FORWARDED_ALLOW_IPS`, Docker secrets), see [`docker-compose.prod.yml`](docker-compose.prod.yml).

### Read-Only Demo Mode

```bash
docker run -p 8000:8000 \
  -e DEMO_READONLY=true \
  -e SECURE_COOKIES=false \
  -e CENTSIBILITY_DB_PATH=/tmp/demo.db \
  ghcr.io/fishteen-com/centsibility:latest
```

## Local Development

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/fishteen-com/centsibility.git
cd centsibility
uv sync --extra dev

# Checks
uv run ruff check .
uv run mypy src tests
uv run pytest

# Run dev server
SECURE_COOKIES=false CENTSIBILITY_DB_PATH=./dev_data/app/centsibility.db \
  uv run uvicorn centsibility.main:app --reload --port 8000
```

## Documentation

- [Tax & Simulation Methodology](docs/tax-methodology.md)
- [Contributing](CONTRIBUTING.md) · [Security Policy](SECURITY.md) · [Code of Conduct](CODE_OF_CONDUCT.md)

## License

[MIT](LICENSE)
