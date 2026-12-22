"""Backward-compatible facade re-exporting `expense_router` from `centsibility.web.expenses`."""

from __future__ import annotations

from centsibility.web.expenses import expense_router

__all__ = ["expense_router"]
