# Contributing to Centsibility

Thank you for your interest in contributing! Centsibility welcomes bug reports, tax table updates, new state tax profiles, bank/brokerage CSV parsers, and feature improvements.

## Privacy Rule (Strict)

**Never commit real financial data, personal configs, bank CSVs, SQLite databases, or secrets.**
All tests and fixtures must use synthetic data. CI enforces a privacy guard on every pull request.

## Development Setup

```bash
uv sync --extra dev
uv run ruff check .
uv run mypy src tests
uv run pytest
```

## Common Ways to Contribute

1. **Annual Tax Table Updates**: Add or update YAML tables in `src/centsibility/data/tax_tables/` with IRS/state sources cited in comments and unit tests verifying edge cases.
2. **State Tax Profiles**: Add a state definition to `src/centsibility/data/state_taxes.yaml` along with tests in `tests/test_state_taxes.py`.
3. **Bank / Brokerage CSV Parsers**: Add a parser + synthetic CSV fixture + tests in `tests/test_bank_csv.py` or `tests/test_brokerage_csv.py`.

## Code Standards

- **Exact Decimal Arithmetic**: Never use IEEE-754 `float` for monetary amounts, tax rates, or percentages. Use `Decimal` and helpers from `centsibility.money`.
- **Strict Typing**: All new code must pass `mypy src tests` and `ruff check .`.
- **Tests**: Include unit tests for any new domain logic, tax rule, or migration.
