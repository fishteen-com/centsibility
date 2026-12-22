"""Composed FastAPI router for Setup Modules 1–4 and JSON Backup/Restore."""

from __future__ import annotations

from fastapi import APIRouter

from centsibility.web.setup.accounts import router as accounts_router
from centsibility.web.setup.backup import router as backup_router
from centsibility.web.setup.holdings import router as holdings_router
from centsibility.web.setup.profile import router as profile_router
from centsibility.web.setup.real_estate import router as real_estate_router
from centsibility.web.setup.spending import router as spending_router

setup_router = APIRouter(prefix="/setup")
setup_router.include_router(profile_router)
setup_router.include_router(real_estate_router)
setup_router.include_router(accounts_router)
setup_router.include_router(holdings_router)
setup_router.include_router(spending_router)
setup_router.include_router(backup_router)

__all__ = ["setup_router"]
