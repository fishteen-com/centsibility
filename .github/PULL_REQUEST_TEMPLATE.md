## Summary
Brief description of what this PR changes and why.

## Checklist
- [ ] No real financial data, personal configs, bank CSVs, or secrets are included (synthetic fixtures only).
- [ ] All monetary/tax/percentage math uses `Decimal` (no `float`).
- [ ] `uv run ruff check .` passes.
- [ ] `uv run mypy src tests` passes.
- [ ] `uv run pytest` passes (with new tests covering added/changed behavior).
