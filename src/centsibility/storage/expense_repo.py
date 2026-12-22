"""SQLite repository mixin for core bank/card transactions, queries, tags, splits, and stats."""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal
from typing import Any

from centsibility.money import ZERO, quantize_cents
from centsibility.storage.category_repo import CategoryRepositoryMixin
from centsibility.storage.models import (
    AccountKind,
    BankTransaction,
    DepositEligibility,
    EligibilityStatus,
)
from centsibility.storage.schema import (
    _SQL_IN_CHUNK_SIZE,
    _chunked,
    _utc_now_iso,
    resolve_tx_sort_clause,
)


class ExpenseRepositoryMixin(CategoryRepositoryMixin):
    """Core CRUD, filtering, pagination, splits, tags, and summary stats for bank transactions."""

    @staticmethod
    def _row_to_bank_transaction(row: sqlite3.Row) -> BankTransaction:
        cols = set(row.keys())
        return BankTransaction(
            id=str(row["id"]),
            parent_tx_id=str(row["parent_tx_id"]) if row["parent_tx_id"] is not None else None,
            is_split_parent=bool(row["is_split_parent"]),
            tax_year=int(row["tax_year"]),
            source_bank=str(row["source_bank"]),
            account_name=str(row["account_name"]),
            account_kind=AccountKind(str(row["account_kind"])),
            tx_date=date.fromisoformat(str(row["tx_date"])),
            description=str(row["description"]),
            display_merchant=str(row["display_merchant"] or "")
            if "display_merchant" in cols
            else "",
            issuer_category=str(row["issuer_category"]),
            deposits_usd=Decimal(str(row["deposits_usd"])),
            deposit_type=str(row["deposit_type"]),
            eligible_deposit=DepositEligibility(str(row["eligible_deposit"])),
            withdrawals_usd=Decimal(str(row["withdrawals_usd"])),
            expense_type=str(row["expense_type"]),
            eligible_expense=EligibilityStatus(str(row["eligible_expense"])),
            is_refund_offset=bool(row["is_refund_offset"]),
            double_count_status=str(row["double_count_status"]),
            comments=str(row["comments"]),
            tags=str(row["tags"] or "") if "tags" in cols else "",
            import_fingerprint=(
                str(row["import_fingerprint"]) if row["import_fingerprint"] is not None else None
            ),
            rule_id=str(row["rule_id"]) if row["rule_id"] is not None else None,
            is_manual_override=bool(row["is_manual_override"]),
        )


    # ------------------------------------------------------------------
    # Bank Transactions CRUD & Unified Filter Builder
    # ------------------------------------------------------------------

    def existing_import_fingerprints(self) -> set[str]:
        """Return all stored transaction import fingerprints for deduplication."""
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT import_fingerprint FROM bank_transactions "
                "WHERE import_fingerprint IS NOT NULL"
            ).fetchall()
            return {str(r["import_fingerprint"]) for r in rows}

    def existing_credit_card_and_bank_cc_years(self) -> tuple[set[int], set[int]]:
        """Return `(credit_card_years, bank_cc_autopay_years)` for Double-Count Guard checks."""
        self._ensure_initialized()
        with self._connect() as conn:
            cc_rows = conn.execute(
                "SELECT DISTINCT tax_year FROM bank_transactions "
                "WHERE account_kind = 'credit_card' AND is_split_parent = 0"
            ).fetchall()
            bank_cc_rows = conn.execute(
                """
                SELECT DISTINCT tax_year FROM bank_transactions
                WHERE account_kind = 'bank'
                  AND is_split_parent = 0
                  AND LOWER(expense_type) = 'credit card'
                  AND eligible_expense != 'Excluded'
                """
            ).fetchall()
            return (
                {int(r["tax_year"]) for r in cc_rows},
                {int(r["tax_year"]) for r in bank_cc_rows},
            )

    def insert_bank_transactions(self, txs: list[BankTransaction]) -> tuple[int, int]:
        """Atomically insert bank/card transactions, skipping duplicate import fingerprints.

        Returns `(inserted_count, skipped_duplicate_count)`.
        """
        self._ensure_initialized()
        if not txs:
            return (0, 0)
        now = _utc_now_iso()
        inserted = 0
        skipped = 0
        with self._connect() as conn:
            for tx in txs:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO bank_transactions (
                        id, parent_tx_id, is_split_parent, tax_year,
                        source_bank, account_name, account_kind, tx_date,
                        description, display_merchant, issuer_category,
                        deposits_usd, deposit_type, eligible_deposit,
                        withdrawals_usd, expense_type, eligible_expense,
                        is_refund_offset, double_count_status, comments, tags,
                        import_fingerprint, rule_id, is_manual_override,
                        created_at, updated_at
                    ) VALUES (
                        ?, ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, ?, ?, ?,
                        ?, ?, ?,
                        ?, ?
                    )
                    """,
                    (
                        tx.id,
                        tx.parent_tx_id,
                        1 if tx.is_split_parent else 0,
                        tx.tax_year,
                        tx.source_bank,
                        tx.account_name,
                        tx.account_kind.value,
                        tx.tx_date.isoformat(),
                        tx.description,
                        tx.display_merchant,
                        tx.issuer_category,
                        str(quantize_cents(tx.deposits_usd)),
                        tx.deposit_type,
                        tx.eligible_deposit.value,
                        str(quantize_cents(tx.withdrawals_usd)),
                        tx.expense_type,
                        tx.eligible_expense.value,
                        1 if tx.is_refund_offset else 0,
                        tx.double_count_status,
                        tx.comments,
                        tx.tags,
                        tx.import_fingerprint,
                        tx.rule_id,
                        1 if tx.is_manual_override else 0,
                        now,
                        now,
                    ),
                )
                if cur.rowcount == 1:
                    inserted += 1
                else:
                    skipped += 1
        return (inserted, skipped)

    def _build_bank_tx_where(
        self,
        *,
        tax_year: int | None = None,
        source_bank: str | None = None,
        account_kind: AccountKind | None = None,
        expense_type: str | None = None,
        expense_types: list[str] | set[str] | None = None,
        eligible_expense: EligibilityStatus | None = None,
        eligible_filter: str | None = None,
        direction: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        min_amount_usd: Decimal | None = None,
        max_amount_usd: Decimal | None = None,
        trip_tag: str | None = None,
        tag: str | None = None,
        search: str | None = None,
        include_split_parents: bool = False,
        flagged_tx_ids: set[str] | None = None,
        allow_uncategorized_sentinel: bool = False,
        search_account_name: bool = False,
    ) -> tuple[str, list[Any], bool, bool]:
        """Build parameterized WHERE SQL shared across transaction listing & paginated queries.

        Returns `(where_sql, params, is_empty_short_circuit, use_flagged_temp_table)`.
        """
        clauses: list[str] = []
        params: list[Any] = []
        use_flagged_temp_table = False

        if not include_split_parents:
            clauses.append("is_split_parent = 0")
        if tax_year is not None:
            clauses.append("tax_year = ?")
            params.append(tax_year)
        if source_bank:
            clauses.append("LOWER(source_bank) = LOWER(?)")
            params.append(source_bank.strip())
        if account_kind is not None:
            clauses.append("account_kind = ?")
            params.append(account_kind.value)
        if expense_types is not None:
            clean_types = sorted({str(t) for t in expense_types if str(t).strip()})
            if not clean_types:
                return ("", [], True, False)
            placeholders = ",".join("?" for _ in clean_types)
            clauses.append(f"expense_type IN ({placeholders})")
            params.extend(clean_types)
        elif allow_uncategorized_sentinel and expense_type == "__uncategorized__":
            clauses.append("expense_type = ''")
        elif expense_type is not None and (not allow_uncategorized_sentinel or expense_type):
            clauses.append("expense_type = ?")
            params.append(expense_type)

        if eligible_expense is not None:
            clauses.append("eligible_expense = ?")
            params.append(eligible_expense.value)
        elif eligible_filter == "Confirmed":
            clauses.append("eligible_expense IN ('Fixed', 'Discretionary')")
        elif eligible_filter == "UpperBound":
            clauses.append("eligible_expense IN ('Fixed', 'Discretionary', 'Maybe')")
        elif eligible_filter in {
            "NotExcluded",
            "NotFixed",
            "NotDiscretionary",
            "NotMaybe",
            "NotUnreviewed",
        }:
            clauses.append("eligible_expense != ?")
            params.append(eligible_filter[3:])
        elif eligible_filter == "FlaggedDoubleCount":
            if not flagged_tx_ids:
                return ("", [], True, False)
            if len(flagged_tx_ids) <= _SQL_IN_CHUNK_SIZE:
                placeholders = ",".join("?" for _ in flagged_tx_ids)
                clauses.append(f"id IN ({placeholders})")
                params.extend(sorted(flagged_tx_ids))
            else:
                clauses.append("id IN (SELECT id FROM _sm_flagged_ids)")
                use_flagged_temp_table = True
        elif eligible_filter in {"Fixed", "Discretionary", "Maybe", "Excluded", "Unreviewed"}:
            clauses.append("eligible_expense = ?")
            params.append(eligible_filter)

        if direction == "withdrawal":
            clauses.append("withdrawals_usd != '0.00'")
        elif direction == "deposit":
            clauses.append("deposits_usd != '0.00'")
        if date_from is not None:
            clauses.append("tx_date >= ?")
            params.append(date_from.isoformat())
        if date_to is not None:
            clauses.append("tx_date <= ?")
            params.append(date_to.isoformat())
        if min_amount_usd is not None:
            clauses.append(
                "(CASE WHEN CAST(withdrawals_usd AS REAL) > 0 "
                "THEN CAST(withdrawals_usd AS REAL) ELSE CAST(deposits_usd AS REAL) END) >= ?"
            )
            params.append(float(quantize_cents(min_amount_usd)))
        if max_amount_usd is not None:
            clauses.append(
                "(CASE WHEN CAST(withdrawals_usd AS REAL) > 0 "
                "THEN CAST(withdrawals_usd AS REAL) ELSE CAST(deposits_usd AS REAL) END) <= ?"
            )
            params.append(float(quantize_cents(max_amount_usd)))
        if trip_tag and trip_tag.strip():
            clauses.append("LOWER(comments) LIKE LOWER(?) ESCAPE '\\'")
            params.append(f"%{self._escape_like(trip_tag.strip())}%")
        if tag and tag.strip():
            clean_tag = tag.strip().lstrip("#").lower()
            clauses.append("(',' || LOWER(tags) || ',') LIKE ? ESCAPE '\\'")
            params.append(f"%,{self._escape_like(clean_tag)},%")
        if search and search.strip():
            like = f"%{self._escape_like(search.strip())}%"
            if search_account_name:
                clauses.append(
                    "(description LIKE ? ESCAPE '\\' OR display_merchant LIKE ? ESCAPE '\\' "
                    "OR comments LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\' "
                    "OR issuer_category LIKE ? ESCAPE '\\' OR account_name LIKE ? ESCAPE '\\')"
                )
                params.extend([like, like, like, like, like, like])
            else:
                clauses.append(
                    "(description LIKE ? ESCAPE '\\' OR display_merchant LIKE ? ESCAPE '\\' "
                    "OR comments LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\' "
                    "OR issuer_category LIKE ? ESCAPE '\\')"
                )
                params.extend([like, like, like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return (where_sql, params, False, use_flagged_temp_table)

    def list_bank_transactions(
        self,
        *,
        tax_year: int | None = None,
        source_bank: str | None = None,
        account_kind: AccountKind | None = None,
        expense_type: str | None = None,
        expense_types: list[str] | set[str] | None = None,
        eligible_expense: EligibilityStatus | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        min_amount_usd: Decimal | None = None,
        max_amount_usd: Decimal | None = None,
        trip_tag: str | None = None,
        tag: str | None = None,
        search: str | None = None,
        include_split_parents: bool = False,
        sort_by: str = "date",
        sort_dir: str = "desc",
        limit: int | None = None,
        offset: int = 0,
    ) -> list[BankTransaction]:
        """Query bank/card transactions with parameterized filters and whitelisted sorting."""
        self._ensure_initialized()
        where_sql, params, is_empty, _ = self._build_bank_tx_where(
            tax_year=tax_year,
            source_bank=source_bank,
            account_kind=account_kind,
            expense_type=expense_type,
            expense_types=expense_types,
            eligible_expense=eligible_expense,
            date_from=date_from,
            date_to=date_to,
            min_amount_usd=min_amount_usd,
            max_amount_usd=max_amount_usd,
            trip_tag=trip_tag,
            tag=tag,
            search=search,
            include_split_parents=include_split_parents,
        )
        if is_empty:
            return []

        _, _, order_sql = resolve_tx_sort_clause(sort_by, sort_dir)
        limit_sql = ""
        if limit is not None:
            limit_sql = " LIMIT ? OFFSET ?"
            params.extend([max(1, limit), max(0, offset)])

        sql = (
            f"SELECT * FROM bank_transactions {where_sql} "  # noqa: S608
            f"ORDER BY {order_sql}{limit_sql}"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
            return [self._row_to_bank_transaction(r) for r in rows]

    def get_bank_transaction(self, tx_id: str) -> BankTransaction | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM bank_transactions WHERE id = ?", (tx_id,)
            ).fetchone()
            return self._row_to_bank_transaction(row) if row is not None else None

    def delete_bank_transaction(self, tx_id: str) -> None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT parent_tx_id FROM bank_transactions WHERE id = ?", (tx_id,)
            ).fetchone()
            if row is not None and row["parent_tx_id"] is not None:
                raise ValueError(
                    "Cannot delete an individual split child row. Unsplit the original transaction."
                )
            conn.execute("DELETE FROM bank_transactions WHERE id = ?", (tx_id,))

    def list_bank_transaction_years(self) -> list[int]:
        """Return distinct tax years present in bank_transactions (newest first)."""
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT tax_year FROM bank_transactions "
                "WHERE is_split_parent = 0 ORDER BY tax_year DESC"
            ).fetchall()
            return [int(r["tax_year"]) for r in rows]

    def list_distinct_source_banks(self) -> list[str]:
        """Return distinct source_bank slugs present in bank_transactions."""
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT source_bank FROM bank_transactions "
                "WHERE is_split_parent = 0 ORDER BY source_bank ASC"
            ).fetchall()
            return [str(r["source_bank"]) for r in rows]

    def query_bank_transactions(
        self,
        *,
        tax_year: int | None = None,
        source_bank: str | None = None,
        account_kind: AccountKind | None = None,
        expense_type: str | None = None,
        expense_types: list[str] | set[str] | None = None,
        eligible_filter: str | None = None,
        direction: str | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
        min_amount_usd: Decimal | None = None,
        max_amount_usd: Decimal | None = None,
        trip_tag: str | None = None,
        tag: str | None = None,
        search: str | None = None,
        flagged_tx_ids: set[str] | None = None,
        sort_by: str = "date",
        sort_dir: str = "desc",
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[BankTransaction], int, Decimal, Decimal, int]:
        """Filter & sort transactions across all pages and return exact-Decimal totals.

        Returns `(page_rows, total_count, sum_withdrawals_usd, sum_deposits_usd, unreviewed_count)`.
        """
        self._ensure_initialized()
        where_sql, params, is_empty, use_flagged_temp_table = self._build_bank_tx_where(
            tax_year=tax_year,
            source_bank=source_bank,
            account_kind=account_kind,
            expense_type=expense_type,
            expense_types=expense_types,
            eligible_filter=eligible_filter,
            direction=direction,
            date_from=date_from,
            date_to=date_to,
            min_amount_usd=min_amount_usd,
            max_amount_usd=max_amount_usd,
            trip_tag=trip_tag,
            tag=tag,
            search=search,
            include_split_parents=False,
            flagged_tx_ids=flagged_tx_ids,
            allow_uncategorized_sentinel=True,
            search_account_name=True,
        )
        if is_empty:
            return ([], 0, ZERO, ZERO, 0)

        _, _, order_sql = resolve_tx_sort_clause(sort_by, sort_dir)
        with self._connect() as conn:
            if use_flagged_temp_table and flagged_tx_ids:
                conn.execute(
                    "CREATE TEMP TABLE IF NOT EXISTS _sm_flagged_ids (id TEXT PRIMARY KEY)"
                )
                conn.execute("DELETE FROM _sm_flagged_ids")
                conn.executemany(
                    "INSERT OR IGNORE INTO _sm_flagged_ids (id) VALUES (?)",
                    [(tid,) for tid in sorted(flagged_tx_ids)],
                )
            summary_rows = conn.execute(
                f"SELECT withdrawals_usd, deposits_usd, eligible_expense "  # noqa: S608
                f"FROM bank_transactions {where_sql}",
                tuple(params),
            ).fetchall()
            total_count = len(summary_rows)
            sum_wdr = ZERO
            sum_dep = ZERO
            unreviewed = 0
            for sr in summary_rows:
                w = Decimal(str(sr["withdrawals_usd"]))
                d = Decimal(str(sr["deposits_usd"]))
                sum_wdr = quantize_cents(sum_wdr + w)
                sum_dep = quantize_cents(sum_dep + d)
                if w > ZERO and str(sr["eligible_expense"]) == EligibilityStatus.UNREVIEWED.value:
                    unreviewed += 1

            page_params = [*params, max(1, limit), max(0, offset)]
            rows = conn.execute(
                f"SELECT * FROM bank_transactions {where_sql} "  # noqa: S608
                f"ORDER BY {order_sql} LIMIT ? OFFSET ?",
                tuple(page_params),
            ).fetchall()
            return (
                [self._row_to_bank_transaction(r) for r in rows],
                total_count,
                sum_wdr,
                sum_dep,
                unreviewed,
            )

    def list_distinct_tags(self) -> list[str]:
        """Return sorted unique #tag slugs across all non-split-parent transactions."""
        self._ensure_initialized()
        seen: set[str] = set()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT DISTINCT tags FROM bank_transactions "
                "WHERE is_split_parent = 0 AND tags != ''"
            ).fetchall()
            for r in rows:
                for tok in str(r["tags"] or "").split(","):
                    clean = tok.strip().lstrip("#").lower()
                    if clean:
                        seen.add(clean)
        return sorted(seen)

    def update_bank_transaction_tags(
        self,
        tx_id: str,
        *,
        expense_type: str,
        eligible_expense: EligibilityStatus,
        deposit_type: str,
        eligible_deposit: DepositEligibility,
        is_refund_offset: bool,
        comments: str,
        display_merchant: str | None = None,
        tags: str | None = None,
    ) -> bool:
        """Update inline-editable fields on a single transaction and lock manual override."""
        self._ensure_initialized()
        now = _utc_now_iso()
        sets = [
            "expense_type = ?",
            "eligible_expense = ?",
            "deposit_type = ?",
            "eligible_deposit = ?",
            "is_refund_offset = ?",
            "comments = ?",
            "is_manual_override = 1",
            "updated_at = ?",
        ]
        params: list[Any] = [
            expense_type.strip()[:120],
            eligible_expense.value,
            deposit_type.strip()[:120],
            eligible_deposit.value,
            1 if is_refund_offset else 0,
            comments.strip()[:500],
            now,
        ]
        if display_merchant is not None:
            sets.append("display_merchant = ?")
            params.append(display_merchant.strip()[:120])
        if tags is not None:
            from centsibility.domain.expenses.merchants import format_tags

            sets.append("tags = ?")
            params.append(format_tags([tags])[:300])
        params.append(tx_id)
        with self._connect() as conn:
            cur = conn.execute(
                f"UPDATE bank_transactions SET {', '.join(sets)} "  # noqa: S608
                "WHERE id = ? AND is_split_parent = 0",
                tuple(params),
            )
            return cur.rowcount == 1

    def get_bank_transactions_by_ids(self, tx_ids: list[str]) -> list[BankTransaction]:
        """Fetch non-split-parent transactions by exact ID list (preserving query order)."""
        self._ensure_initialized()
        cleaned_ids = [tid.strip() for tid in tx_ids if tid.strip()]
        if not cleaned_ids:
            return []
        collected: list[BankTransaction] = []
        with self._connect() as conn:
            for chunk in _chunked(cleaned_ids):
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT * FROM bank_transactions "  # noqa: S608
                    f"WHERE is_split_parent = 0 AND id IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                collected.extend(self._row_to_bank_transaction(r) for r in rows)
        collected.sort(key=lambda tx: (tx.tx_date, tx.id), reverse=True)
        return collected

    def bulk_update_bank_transactions(
        self,
        tx_ids: list[str],
        *,
        expense_type: str | None = None,
        eligible_expense: EligibilityStatus | None = None,
        is_refund_offset: bool | None = None,
        double_count_status: str | None = None,
        auto_fill_unreviewed_bucket: bool = False,
    ) -> int:
        """Atomically bulk-update selected transactions and mark them as manual overrides."""
        self._ensure_initialized()
        cleaned_ids = [tid.strip() for tid in tx_ids if tid.strip()]
        if not cleaned_ids:
            return 0
        sets: list[str] = ["is_manual_override = 1", "updated_at = ?"]
        base_params: list[Any] = [_utc_now_iso()]
        if expense_type is not None:
            sets.append("expense_type = ?")
            base_params.append(expense_type.strip()[:120])
        if eligible_expense is not None:
            sets.append("eligible_expense = ?")
            base_params.append(eligible_expense.value)
        elif expense_type is not None and auto_fill_unreviewed_bucket:
            from centsibility.domain.expenses.taxonomy import default_bucket_for_category

            default_elig = default_bucket_for_category(
                expense_type, bucket_overrides=self.get_category_default_buckets()
            )
            if default_elig is not EligibilityStatus.UNREVIEWED:
                sets.append(
                    "eligible_expense = CASE WHEN eligible_expense = 'Unreviewed' "
                    "THEN ? ELSE eligible_expense END"
                )
                base_params.append(default_elig.value)
        if is_refund_offset is not None:
            sets.append("is_refund_offset = ?")
            base_params.append(1 if is_refund_offset else 0)
        if double_count_status is not None:
            sets.append("double_count_status = ?")
            base_params.append(double_count_status)

        updated = 0
        with self._connect() as conn:
            for chunk in _chunked(cleaned_ids):
                placeholders = ",".join("?" for _ in chunk)
                cur = conn.execute(
                    f"UPDATE bank_transactions SET {', '.join(sets)} "  # noqa: S608
                    f"WHERE is_split_parent = 0 AND id IN ({placeholders})",
                    tuple([*base_params, *chunk]),
                )
                updated += int(cur.rowcount)
        return updated

    def delete_bank_transactions(self, tx_ids: list[str]) -> tuple[int, int]:
        """Atomically delete non-split-child transactions. Returns `(deleted, skipped_children)`."""
        self._ensure_initialized()
        cleaned_ids = [tid.strip() for tid in tx_ids if tid.strip()]
        if not cleaned_ids:
            return (0, 0)
        deleted = 0
        skipped_children = 0
        with self._connect() as conn:
            for chunk in _chunked(cleaned_ids):
                placeholders = ",".join("?" for _ in chunk)
                child_row = conn.execute(
                    f"SELECT COUNT(*) AS cnt FROM bank_transactions "  # noqa: S608
                    f"WHERE parent_tx_id IS NOT NULL AND id IN ({placeholders})",
                    tuple(chunk),
                ).fetchone()
                skipped_children += int(child_row["cnt"] or 0)
                cur = conn.execute(
                    f"DELETE FROM bank_transactions "  # noqa: S608
                    f"WHERE parent_tx_id IS NULL AND id IN ({placeholders})",
                    tuple(chunk),
                )
                deleted += int(cur.rowcount)
        return (deleted, skipped_children)

    def split_bank_transaction(
        self,
        parent_id: str,
        parts: list[Any],
    ) -> list[BankTransaction]:
        """Atomically split a transaction into 2+ child rows preserving exact Decimal cent sum."""
        from centsibility.domain.expenses.splits import build_split_children

        self._ensure_initialized()
        parent = self.get_bank_transaction(parent_id)
        if parent is None:
            raise ValueError("Transaction not found.")
        children = build_split_children(parent, parts)
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                "UPDATE bank_transactions SET is_split_parent = 1, updated_at = ? WHERE id = ?",
                (now, parent.id),
            )
            for child in children:
                conn.execute(
                    """
                    INSERT INTO bank_transactions (
                        id, parent_tx_id, is_split_parent, tax_year,
                        source_bank, account_name, account_kind, tx_date,
                        description, issuer_category,
                        deposits_usd, deposit_type, eligible_deposit,
                        withdrawals_usd, expense_type, eligible_expense,
                        is_refund_offset, double_count_status, comments,
                        import_fingerprint, rule_id, is_manual_override,
                        created_at, updated_at
                    ) VALUES (
                        ?, ?, 0, ?,
                        ?, ?, ?, ?,
                        ?, ?,
                        ?, ?, ?,
                        ?, ?, ?,
                        ?, '', ?,
                        NULL, NULL, 1,
                        ?, ?
                    )
                    """,
                    (
                        child.id,
                        child.parent_tx_id,
                        child.tax_year,
                        child.source_bank,
                        child.account_name,
                        child.account_kind.value,
                        child.tx_date.isoformat(),
                        child.description,
                        child.issuer_category,
                        str(quantize_cents(child.deposits_usd)),
                        child.deposit_type,
                        child.eligible_deposit.value,
                        str(quantize_cents(child.withdrawals_usd)),
                        child.expense_type,
                        child.eligible_expense.value,
                        1 if child.is_refund_offset else 0,
                        child.comments,
                        now,
                        now,
                    ),
                )
        return children

    def unsplit_bank_transaction(self, parent_id: str) -> bool:
        """Delete split children and restore the original parent row."""
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT id, is_split_parent FROM bank_transactions WHERE id = ?", (parent_id,)
            ).fetchone()
            if row is None or not bool(row["is_split_parent"]):
                return False
            conn.execute("DELETE FROM bank_transactions WHERE parent_tx_id = ?", (parent_id,))
            conn.execute(
                "UPDATE bank_transactions SET is_split_parent = 0, updated_at = ? WHERE id = ?",
                (now, parent_id),
            )
            return True


    def get_bank_transaction_stats(self) -> dict[str, Any]:
        """Return lightweight counts by year/bank/review status for the import overview."""
        self._ensure_initialized()
        with self._connect() as conn:
            totals = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_count,
                    SUM(CASE WHEN withdrawals_usd != '0.00' AND eligible_expense = 'Unreviewed'
                        THEN 1 ELSE 0 END) AS unreviewed_count,
                    COUNT(DISTINCT source_bank) AS bank_count,
                    COUNT(DISTINCT tax_year) AS year_count
                FROM bank_transactions
                WHERE is_split_parent = 0
                """
            ).fetchone()
            by_source = conn.execute(
                """
                SELECT
                    tax_year, source_bank, account_name, account_kind,
                    COUNT(*) AS tx_count,
                    SUM(CASE WHEN withdrawals_usd != '0.00' AND eligible_expense = 'Unreviewed'
                        THEN 1 ELSE 0 END) AS unreviewed_count,
                    MIN(tx_date) AS min_date,
                    MAX(tx_date) AS max_date
                FROM bank_transactions
                WHERE is_split_parent = 0
                GROUP BY tax_year, source_bank, account_name, account_kind
                ORDER BY tax_year DESC, source_bank ASC, account_name ASC
                """
            ).fetchall()
            return {
                "total_count": int(totals["total_count"] or 0),
                "unreviewed_count": int(totals["unreviewed_count"] or 0),
                "bank_count": int(totals["bank_count"] or 0),
                "year_count": int(totals["year_count"] or 0),
                "batches": [dict(r) for r in by_source],
            }

    def count_unreviewed_withdrawals_by_year(self) -> list[tuple[int, int]]:
        """Return `[(tax_year, unreviewed_withdrawal_count), ...]` for years with >0 unreviewed."""
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT tax_year, COUNT(*) AS cnt
                FROM bank_transactions
                WHERE is_split_parent = 0
                  AND withdrawals_usd NOT IN ('0.00', '0', '0.0', '')
                  AND eligible_expense = ?
                GROUP BY tax_year
                ORDER BY tax_year DESC
                """,
                (EligibilityStatus.UNREVIEWED.value,),
            ).fetchall()
            return [(int(r["tax_year"]), int(r["cnt"])) for r in rows if int(r["cnt"] or 0) > 0]

    def list_distinct_expense_types(self) -> list[str]:
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT expense_type FROM bank_transactions
                WHERE expense_type != '' AND is_split_parent = 0
                ORDER BY expense_type ASC
                """
            ).fetchall()
            return [str(r["expense_type"]) for r in rows]

