"""Parameterized SQLite repository facade composing focused storage mixins.

All monetary amounts, rates, and quantities are persisted strictly as exact `Decimal` strings
(`TEXT` columns). No personal `config.yaml`, CSV host mounts, or fallback balances are read.
"""

from __future__ import annotations

from centsibility.storage.budget_repo import BudgetRepositoryMixin
from centsibility.storage.cc_reconcile_repo import CcReconcileRepositoryMixin
from centsibility.storage.plan_repo import PlanRepositoryMixin
from centsibility.storage.schema import (
    _SQL_IN_CHUNK_SIZE,
    SCHEMA_VERSION,
    default_db_path,
    resolve_tx_sort_clause,
)
from centsibility.storage.trips_repo import TripsRepositoryMixin


class CentsibilityStore(
    PlanRepositoryMixin,
    TripsRepositoryMixin,
    BudgetRepositoryMixin,
    CcReconcileRepositoryMixin,
):
    """SQLite-backed CRUD store for all UI-managed household planning & expense data."""


__all__ = [
    "SCHEMA_VERSION",
    "CentsibilityStore",
    "_SQL_IN_CHUNK_SIZE",
    "default_db_path",
    "resolve_tx_sort_clause",
]
