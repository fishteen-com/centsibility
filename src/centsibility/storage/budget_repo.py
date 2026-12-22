"""SQLite repository mixin for recon buckets, budget targets, statement recon & recurring."""

from __future__ import annotations

import sqlite3
import uuid
from decimal import Decimal

from centsibility.money import quantize_cents
from centsibility.storage.expense_repo import ExpenseRepositoryMixin
from centsibility.storage.models import (
    AnnualReconciliationItem,
    MonthlyBudgetTarget,
    ReconciliationBucketKind,
    ReconciliationSourceMode,
    StatementReconciliation,
)
from centsibility.storage.schema import _utc_now_iso


class BudgetRepositoryMixin(ExpenseRepositoryMixin):
    """Annual recon items, Flex budget targets, statement reconciliations & recurring."""

    @staticmethod
    def _row_to_reconciliation_item(row: sqlite3.Row) -> AnnualReconciliationItem:
        return AnnualReconciliationItem(
            id=str(row["id"]),
            tax_year=int(row["tax_year"]),
            label=str(row["label"]),
            bucket_kind=ReconciliationBucketKind(str(row["bucket_kind"])),
            source_mode=ReconciliationSourceMode(str(row["source_mode"])),
            linked_expense_type=(
                str(row["linked_expense_type"])
                if row["linked_expense_type"] is not None
                else None
            ),
            annual_amount_usd=Decimal(str(row["annual_amount_usd"])),
            notes=str(row["notes"]),
            sort_order=int(row["sort_order"]),
        )


    # ------------------------------------------------------------------
    # Annual Reconciliation Buckets
    # ------------------------------------------------------------------

    def list_reconciliation_items(self, tax_year: int) -> list[AnnualReconciliationItem]:
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM annual_reconciliation_items
                WHERE tax_year = ?
                ORDER BY sort_order ASC, label ASC
                """,
                (tax_year,),
            ).fetchall()
            return [self._row_to_reconciliation_item(r) for r in rows]

    def upsert_reconciliation_item(self, item: AnnualReconciliationItem) -> None:
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO annual_reconciliation_items (
                    id, tax_year, label, bucket_kind, source_mode,
                    linked_expense_type, annual_amount_usd, notes, sort_order, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    tax_year = excluded.tax_year,
                    label = excluded.label,
                    bucket_kind = excluded.bucket_kind,
                    source_mode = excluded.source_mode,
                    linked_expense_type = excluded.linked_expense_type,
                    annual_amount_usd = excluded.annual_amount_usd,
                    notes = excluded.notes,
                    sort_order = excluded.sort_order,
                    updated_at = excluded.updated_at
                """,
                (
                    item.id,
                    item.tax_year,
                    item.label,
                    item.bucket_kind.value,
                    item.source_mode.value,
                    item.linked_expense_type,
                    str(quantize_cents(item.annual_amount_usd)),
                    item.notes,
                    item.sort_order,
                    now,
                ),
            )

    def delete_reconciliation_item(self, item_id: str) -> None:
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute("DELETE FROM annual_reconciliation_items WHERE id = ?", (item_id,))

    def copy_reconciliation_items_from_year(self, source_year: int, target_year: int) -> int:
        """Copy breakdown/reconciliation buckets from `source_year` to `target_year` (skip dups)."""
        self._ensure_initialized()
        if source_year == target_year:
            return 0
        src_items = self.list_reconciliation_items(source_year)
        if not src_items:
            return 0
        existing_labels = {
            item.label.strip().lower() for item in self.list_reconciliation_items(target_year)
        }
        copied = 0
        for item in src_items:
            if item.label.strip().lower() in existing_labels:
                continue
            cloned = item.model_copy(
                update={"id": uuid.uuid4().hex, "tax_year": target_year}
            )
            self.upsert_reconciliation_item(cloned)
            existing_labels.add(item.label.strip().lower())
            copied += 1
        return copied


    # ------------------------------------------------------------------
    # Flex Budget Monthly Pacing Targets
    # ------------------------------------------------------------------

    def list_monthly_budget_targets(self) -> list[MonthlyBudgetTarget]:
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT category_key, label, monthly_target_usd, rollover_enabled "
                "FROM monthly_budget_targets ORDER BY label ASC"
            ).fetchall()
            return [
                MonthlyBudgetTarget(
                    category_key=str(r["category_key"]),
                    label=str(r["label"]),
                    monthly_target_usd=Decimal(str(r["monthly_target_usd"])),
                    rollover_enabled=bool(r["rollover_enabled"]),
                )
                for r in rows
            ]

    def upsert_monthly_budget_target(self, target: MonthlyBudgetTarget) -> None:
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO monthly_budget_targets (
                    category_key, label, monthly_target_usd, rollover_enabled, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(category_key) DO UPDATE SET
                    label = excluded.label,
                    monthly_target_usd = excluded.monthly_target_usd,
                    rollover_enabled = excluded.rollover_enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    self._norm_category_key(target.category_key),
                    target.label.strip()[:120],
                    str(quantize_cents(target.monthly_target_usd)),
                    1 if target.rollover_enabled else 0,
                    now,
                ),
            )

    def delete_monthly_budget_target(self, category_key: str) -> None:
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM monthly_budget_targets WHERE category_key = ?",
                (self._norm_category_key(category_key),),
            )

    # ------------------------------------------------------------------
    # Statement Balance Reconciliations (Coverage Matrix)
    # ------------------------------------------------------------------

    def list_statement_reconciliations(
        self, *, tax_year: int | None = None
    ) -> list[StatementReconciliation]:
        self._ensure_initialized()
        with self._connect() as conn:
            if tax_year is not None:
                rows = conn.execute(
                    "SELECT * FROM statement_reconciliations WHERE tax_year = ? "
                    "ORDER BY tax_year DESC, month DESC, account_name ASC",
                    (tax_year,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM statement_reconciliations "
                    "ORDER BY tax_year DESC, month DESC, account_name ASC"
                ).fetchall()
            return [
                StatementReconciliation(
                    id=str(r["id"]),
                    tax_year=int(r["tax_year"]),
                    month=int(r["month"]),
                    source_bank=str(r["source_bank"]),
                    account_name=str(r["account_name"]),
                    statement_ending_balance_usd=Decimal(str(r["statement_ending_balance_usd"])),
                    notes=str(r["notes"] or ""),
                )
                for r in rows
            ]

    def upsert_statement_reconciliation(self, rec: StatementReconciliation) -> None:
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO statement_reconciliations (
                    id, tax_year, month, source_bank, account_name,
                    statement_ending_balance_usd, notes, reconciled_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(tax_year, month, source_bank, account_name) DO UPDATE SET
                    statement_ending_balance_usd = excluded.statement_ending_balance_usd,
                    notes = excluded.notes,
                    reconciled_at = excluded.reconciled_at
                """,
                (
                    rec.id,
                    rec.tax_year,
                    rec.month,
                    rec.source_bank.strip(),
                    rec.account_name.strip(),
                    str(quantize_cents(rec.statement_ending_balance_usd)),
                    rec.notes.strip()[:300],
                    now,
                ),
            )

    def delete_statement_reconciliation(self, rec_id: str) -> None:
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute("DELETE FROM statement_reconciliations WHERE id = ?", (rec_id,))


    # ------------------------------------------------------------------
    # Recurring Bills Dismissed Merchants
    # ------------------------------------------------------------------

    def list_dismissed_recurring_merchants(self) -> list[tuple[str, str, str]]:
        """Return `(merchant_key, merchant_label, dismissed_at)` rows ordered by label."""
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT merchant_key, merchant_label, dismissed_at "
                "FROM recurring_dismissed_merchants "
                "ORDER BY LOWER(merchant_label) ASC"
            ).fetchall()
        return [
            (str(r["merchant_key"]), str(r["merchant_label"]), str(r["dismissed_at"]))
            for r in rows
        ]

    def dismiss_recurring_merchant(self, merchant: str) -> bool:
        """Mark a merchant as 'Not a recurring bill' so it is excluded from Recurring reports."""
        self._ensure_initialized()
        label = merchant.strip()
        key = label.lower()
        if not key:
            return False
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "INSERT INTO recurring_dismissed_merchants "
                "(merchant_key, merchant_label, dismissed_at) VALUES (?, ?, ?) "
                "ON CONFLICT(merchant_key) DO UPDATE SET "
                "merchant_label = excluded.merchant_label, dismissed_at = excluded.dismissed_at",
                (key, label, now),
            )
            return cur.rowcount > 0

    def restore_recurring_merchant(self, merchant_key: str) -> bool:
        """Remove a merchant from the recurring-bills ignore list."""
        self._ensure_initialized()
        key = merchant_key.strip().lower()
        if not key:
            return False
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM recurring_dismissed_merchants WHERE merchant_key = ?",
                (key,),
            )
            return cur.rowcount > 0
