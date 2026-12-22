"""Composed FastAPI router for the Spending Analyzer (`/expenses/*`)."""

from __future__ import annotations

from fastapi import APIRouter

from centsibility.web.expenses.categories import router as categories_router
from centsibility.web.expenses.dashboard import (
    expenses_dashboard_view,
)
from centsibility.web.expenses.dashboard import (
    router as dashboard_router,
)
from centsibility.web.expenses.exports import router as exports_router
from centsibility.web.expenses.import_rules import router as import_rules_router
from centsibility.web.expenses.recurring import router as recurring_router
from centsibility.web.expenses.reports import router as reports_router
from centsibility.web.expenses.transactions import router as transactions_router
from centsibility.web.expenses.trips import router as trips_router

expense_router = APIRouter(prefix="/expenses")
expense_router.add_api_route("", expenses_dashboard_view, methods=["GET"])
expense_router.include_router(dashboard_router)
expense_router.include_router(import_rules_router)
expense_router.include_router(transactions_router)
expense_router.include_router(recurring_router)
expense_router.include_router(categories_router)
expense_router.include_router(reports_router)
expense_router.include_router(exports_router)
expense_router.include_router(trips_router)

__all__ = ["expense_router"]
