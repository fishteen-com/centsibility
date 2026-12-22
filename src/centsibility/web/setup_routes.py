"""Backward-compatible facade re-exporting `setup_router` from `centsibility.web.setup`."""

from __future__ import annotations

from centsibility.web.setup import setup_router

__all__ = ["setup_router"]
