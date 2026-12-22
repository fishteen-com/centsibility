"""SQLite repository mixin for taxable cost-basis lots, retirement positions, and sale ledger."""

from __future__ import annotations

import sqlite3
from datetime import date
from decimal import Decimal

from centsibility.config import TaxBucket
from centsibility.money import ZERO, quantize_cents
from centsibility.storage.models import LotMergeSummary, UiPosition, UiTaxLot
from centsibility.storage.schema import SqliteConnectionBase, _utc_now_iso


class HoldingsRepositoryMixin(SqliteConnectionBase):
    """CRUD, deduplicated merge, and executed-sale recording for tax lots & account positions."""

    # ------------------------------------------------------------------
    # Module 3: Taxable Cost Basis & Lots
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_lot(row: sqlite3.Row) -> UiTaxLot:
        price_raw = row["current_price_usd"]
        lot_no_raw = row["lot_number"]
        div_raw = row["dividend_yield"]
        return UiTaxLot(
            id=row["id"],
            account_id=row["account_id"],
            symbol=row["symbol"],
            lot_number=str(lot_no_raw).strip() if lot_no_raw else None,
            acquired_date=date.fromisoformat(row["acquired_date"]),
            quantity=Decimal(row["quantity"]),
            cost_basis_usd=Decimal(row["cost_basis_usd"]),
            current_price_usd=Decimal(price_raw) if price_raw is not None else None,
            current_value_usd=Decimal(row["current_value_usd"]),
            dividend_yield=Decimal(div_raw) if div_raw is not None else None,
        )

    def _list_lots_tx(
        self, conn: sqlite3.Connection, *, account_id: str | None = None
    ) -> list[UiTaxLot]:
        if account_id is not None:
            rows = conn.execute(
                """
                SELECT * FROM tax_lots
                WHERE account_id = ?
                ORDER BY symbol ASC, acquired_date ASC, id ASC
                """,
                (account_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tax_lots ORDER BY account_id ASC, symbol ASC, acquired_date ASC"
            ).fetchall()
        return [self._row_to_lot(r) for r in rows]

    def list_lots(self, *, account_id: str | None = None) -> list[UiTaxLot]:
        self._ensure_initialized()
        with self._connect() as conn:
            return self._list_lots_tx(conn, account_id=account_id)

    def get_lot(self, lot_id: str) -> UiTaxLot | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM tax_lots WHERE id = ?", (lot_id,)).fetchone()
            return self._row_to_lot(row) if row is not None else None

    def upsert_lot(self, lot: UiTaxLot) -> None:
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            self._upsert_lot_tx(conn, lot, now=now)

    @staticmethod
    def _upsert_lot_tx(conn: sqlite3.Connection, lot: UiTaxLot, *, now: str) -> None:
        cleaned_lot_no = (lot.lot_number or "").strip() or None
        conn.execute(
            """
            INSERT INTO tax_lots (
                id, account_id, symbol, lot_number, acquired_date, quantity,
                cost_basis_usd, current_price_usd, current_value_usd, dividend_yield, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                account_id = excluded.account_id,
                symbol = excluded.symbol,
                lot_number = excluded.lot_number,
                acquired_date = excluded.acquired_date,
                quantity = excluded.quantity,
                cost_basis_usd = excluded.cost_basis_usd,
                current_price_usd = excluded.current_price_usd,
                current_value_usd = excluded.current_value_usd,
                dividend_yield = excluded.dividend_yield,
                updated_at = excluded.updated_at
            """,
            (
                lot.id,
                lot.account_id,
                lot.symbol.strip().upper(),
                cleaned_lot_no,
                lot.acquired_date.isoformat(),
                str(lot.quantity),
                str(quantize_cents(lot.cost_basis_usd)),
                str(lot.current_price_usd) if lot.current_price_usd is not None else None,
                str(quantize_cents(lot.current_value_usd)),
                str(lot.dividend_yield) if lot.dividend_yield is not None else None,
                now,
            ),
        )

    def upsert_lot_dedup(self, lot: UiTaxLot) -> tuple[UiTaxLot, str]:
        """Upsert a lot while deduplicating on `(account_id, symbol, lot_number | spec)`."""
        self._ensure_initialized()
        existing_by_id = self.get_lot(lot.id)
        if existing_by_id is not None:
            self.upsert_lot(lot)
            return lot, "updated"

        target_key = lot.dedup_key()
        for existing in self.list_lots(account_id=lot.account_id):
            if existing.dedup_key() == target_key:
                merged = lot.model_copy(update={"id": existing.id})
                self.upsert_lot(merged)
                return merged, "deduplicated"

        self.upsert_lot(lot)
        return lot, "created"

    @staticmethod
    def _plan_lot_merge(
        existing: list[UiTaxLot],
        incoming: list[UiTaxLot],
        *,
        scope_symbol: str | None = None,
        remove_missing: bool = False,
    ) -> tuple[list[UiTaxLot], list[UiTaxLot], list[str], LotMergeSummary]:
        """Compute deduplicated merge plan preserving multiset matches without duplicate rows."""
        scoped_sym = scope_symbol.strip().upper() if scope_symbol else None
        in_scope = [
            lot for lot in existing if (scoped_sym is None or lot.symbol.upper() == scoped_sym)
        ]

        buckets: dict[tuple[str, str, str], list[UiTaxLot]] = {}
        for lot in in_scope:
            buckets.setdefault(lot.dedup_key(), []).append(lot)

        to_insert: list[UiTaxLot] = []
        to_update: list[UiTaxLot] = []
        unchanged = 0
        matched_ids: set[str] = set()

        for inc in incoming:
            key = inc.dedup_key()
            candidates = buckets.get(key)
            if candidates:
                match = candidates.pop(0)
                matched_ids.add(match.id)
                preserved_div = (
                    inc.dividend_yield if inc.dividend_yield is not None else match.dividend_yield
                )
                merged = inc.model_copy(
                    update={"id": match.id, "dividend_yield": preserved_div}
                )
                if (
                    quantize_cents(merged.cost_basis_usd) == quantize_cents(match.cost_basis_usd)
                    and merged.quantity == match.quantity
                    and quantize_cents(merged.current_value_usd)
                    == quantize_cents(match.current_value_usd)
                    and merged.current_price_usd == match.current_price_usd
                    and merged.acquired_date == match.acquired_date
                    and (merged.lot_number or "") == (match.lot_number or "")
                    and merged.dividend_yield == match.dividend_yield
                ):
                    unchanged += 1
                else:
                    to_update.append(merged)
            else:
                to_insert.append(inc)

        to_delete_ids = (
            [lot.id for lot in in_scope if lot.id not in matched_ids] if remove_missing else []
        )
        summary = LotMergeSummary(
            added=len(to_insert),
            updated=len(to_update),
            unchanged=unchanged,
            removed=len(to_delete_ids),
        )
        return to_insert, to_update, to_delete_ids, summary

    def preview_merge_account_lots(
        self,
        account_id: str,
        incoming: list[UiTaxLot],
        *,
        scope_symbol: str | None = None,
        remove_missing: bool = False,
    ) -> LotMergeSummary:
        """Dry-run deduplicated merge counts for UI import preview."""
        existing = self.list_lots(account_id=account_id)
        _, _, _, summary = self._plan_lot_merge(
            existing,
            incoming,
            scope_symbol=scope_symbol,
            remove_missing=remove_missing,
        )
        return summary

    def merge_account_lots(
        self,
        account_id: str,
        incoming: list[UiTaxLot],
        *,
        scope_symbol: str | None = None,
        remove_missing: bool = False,
    ) -> LotMergeSummary:
        """Atomically merge (or snapshot-sync) incoming lots with per-account deduplication."""
        for lot in incoming:
            if lot.account_id != account_id:
                raise ValueError(
                    f"Lot {lot.id!r} account_id {lot.account_id!r} != target {account_id!r}"
                )
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            existing = self._list_lots_tx(conn, account_id=account_id)
            to_insert, to_update, to_delete_ids, summary = self._plan_lot_merge(
                existing,
                incoming,
                scope_symbol=scope_symbol,
                remove_missing=remove_missing,
            )
            for lot_id in to_delete_ids:
                conn.execute("DELETE FROM tax_lots WHERE id = ?", (lot_id,))
            for lot in to_update:
                self._upsert_lot_tx(conn, lot, now=now)
            for lot in to_insert:
                self._upsert_lot_tx(conn, lot, now=now)
            conn.execute(
                "UPDATE accounts SET last_synced_at = ?, last_synced_source = 'lots CSV' "
                "WHERE id = ?",
                (now, account_id),
            )
        return summary

    def delete_lot(self, lot_id: str) -> bool:
        self._ensure_initialized()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM tax_lots WHERE id = ?", (lot_id,))
            return cur.rowcount > 0

    def lots_dividend_yield_by_account(self) -> dict[str, Decimal]:
        """Compute value-weighted trailing dividend yield per account from its tax lots."""
        val_totals: dict[str, Decimal] = {}
        div_totals: dict[str, Decimal] = {}
        has_yield: set[str] = set()
        for lot in self.list_lots():
            if lot.current_value_usd <= ZERO:
                continue
            val_totals[lot.account_id] = (
                val_totals.get(lot.account_id, ZERO) + lot.current_value_usd
            )
            if lot.dividend_yield is not None:
                has_yield.add(lot.account_id)
                div_totals[lot.account_id] = (
                    div_totals.get(lot.account_id, ZERO)
                    + lot.current_value_usd * lot.dividend_yield
                )
        result: dict[str, Decimal] = {}
        for acct_id in has_yield:
            tot_val = val_totals.get(acct_id, ZERO)
            if tot_val > ZERO:
                result[acct_id] = (div_totals.get(acct_id, ZERO) / tot_val).quantize(
                    Decimal("0.0001")
                )
        return result

    # ------------------------------------------------------------------
    # Module 3B: Retirement / Non-Taxable Account Holdings (Ticker + Shares)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_position(row: sqlite3.Row) -> UiPosition:
        price_raw = row["current_price_usd"]
        return UiPosition(
            id=row["id"],
            account_id=row["account_id"],
            symbol=row["symbol"],
            quantity=Decimal(row["quantity"]),
            current_price_usd=Decimal(price_raw) if price_raw is not None else None,
            current_value_usd=Decimal(row["current_value_usd"]),
        )

    def _list_positions_tx(
        self, conn: sqlite3.Connection, *, account_id: str | None = None
    ) -> list[UiPosition]:
        if account_id is not None:
            rows = conn.execute(
                """
                SELECT * FROM account_positions
                WHERE account_id = ?
                ORDER BY symbol ASC, id ASC
                """,
                (account_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM account_positions ORDER BY account_id ASC, symbol ASC, id ASC"
            ).fetchall()
        return [self._row_to_position(r) for r in rows]

    def list_positions(self, *, account_id: str | None = None) -> list[UiPosition]:
        self._ensure_initialized()
        with self._connect() as conn:
            return self._list_positions_tx(conn, account_id=account_id)

    def get_position(self, position_id: str) -> UiPosition | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM account_positions WHERE id = ?", (position_id,)
            ).fetchone()
            return self._row_to_position(row) if row is not None else None

    @staticmethod
    def _upsert_position_tx(conn: sqlite3.Connection, pos: UiPosition, *, now: str) -> None:
        conn.execute(
            """
            INSERT INTO account_positions (
                id, account_id, symbol, quantity, current_price_usd, current_value_usd, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                account_id = excluded.account_id,
                symbol = excluded.symbol,
                quantity = excluded.quantity,
                current_price_usd = excluded.current_price_usd,
                current_value_usd = excluded.current_value_usd,
                updated_at = excluded.updated_at
            """,
            (
                pos.id,
                pos.account_id,
                pos.symbol.strip().upper(),
                str(pos.quantity),
                str(pos.current_price_usd) if pos.current_price_usd is not None else None,
                str(quantize_cents(pos.current_value_usd)),
                now,
            ),
        )

    def upsert_position(self, pos: UiPosition) -> None:
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            self._upsert_position_tx(conn, pos, now=now)

    def upsert_position_dedup(self, pos: UiPosition) -> tuple[UiPosition, str]:
        """Upsert a holding while deduplicating on `(account_id, SYMBOL)`."""
        self._ensure_initialized()
        existing_by_id = self.get_position(pos.id)
        if existing_by_id is not None:
            self.upsert_position(pos)
            return pos, "updated"

        target_key = pos.dedup_key()
        for existing in self.list_positions(account_id=pos.account_id):
            if existing.dedup_key() == target_key:
                merged = pos.model_copy(update={"id": existing.id})
                self.upsert_position(merged)
                return merged, "deduplicated"

        self.upsert_position(pos)
        return pos, "created"

    @staticmethod
    def _plan_position_merge(
        existing: list[UiPosition],
        incoming: list[UiPosition],
        *,
        remove_missing: bool = False,
    ) -> tuple[list[UiPosition], list[UiPosition], list[str], LotMergeSummary]:
        by_key: dict[tuple[str, str], UiPosition] = {p.dedup_key(): p for p in existing}
        to_insert: list[UiPosition] = []
        to_update: list[UiPosition] = []
        unchanged = 0
        matched_ids: set[str] = set()

        for inc in incoming:
            match = by_key.get(inc.dedup_key())
            if match is not None:
                matched_ids.add(match.id)
                merged = inc.model_copy(update={"id": match.id})
                if (
                    merged.quantity == match.quantity
                    and quantize_cents(merged.current_value_usd)
                    == quantize_cents(match.current_value_usd)
                    and merged.current_price_usd == match.current_price_usd
                ):
                    unchanged += 1
                else:
                    to_update.append(merged)
            else:
                to_insert.append(inc)

        to_delete_ids = (
            [p.id for p in existing if p.id not in matched_ids] if remove_missing else []
        )
        summary = LotMergeSummary(
            added=len(to_insert),
            updated=len(to_update),
            unchanged=unchanged,
            removed=len(to_delete_ids),
        )
        return to_insert, to_update, to_delete_ids, summary

    def preview_merge_account_positions(
        self,
        account_id: str,
        incoming: list[UiPosition],
        *,
        remove_missing: bool = False,
    ) -> LotMergeSummary:
        existing = self.list_positions(account_id=account_id)
        _, _, _, summary = self._plan_position_merge(
            existing, incoming, remove_missing=remove_missing
        )
        return summary

    def merge_account_positions(
        self,
        account_id: str,
        incoming: list[UiPosition],
        *,
        remove_missing: bool = False,
    ) -> LotMergeSummary:
        for pos in incoming:
            if pos.account_id != account_id:
                raise ValueError(
                    f"Position {pos.id!r} account_id {pos.account_id!r} != target {account_id!r}"
                )
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            existing = self._list_positions_tx(conn, account_id=account_id)
            to_insert, to_update, to_delete_ids, summary = self._plan_position_merge(
                existing, incoming, remove_missing=remove_missing
            )
            for pos_id in to_delete_ids:
                conn.execute("DELETE FROM account_positions WHERE id = ?", (pos_id,))
            for pos in to_update:
                self._upsert_position_tx(conn, pos, now=now)
            for pos in to_insert:
                self._upsert_position_tx(conn, pos, now=now)
            conn.execute(
                "UPDATE accounts SET last_synced_at = ?, last_synced_source = 'holdings CSV' "
                "WHERE id = ?",
                (now, account_id),
            )
        return summary

    def delete_position(self, position_id: str) -> bool:
        self._ensure_initialized()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM account_positions WHERE id = ?", (position_id,))
            return cur.rowcount > 0

    def positions_value_by_account(self) -> dict[str, Decimal]:
        totals: dict[str, Decimal] = {}
        for pos in self.list_positions():
            totals[pos.account_id] = quantize_cents(
                totals.get(pos.account_id, ZERO) + pos.current_value_usd
            )
        return totals

    # ------------------------------------------------------------------
    # Executed Sale Ledger (Idempotent Lot Trim + Cash Credit)
    # ------------------------------------------------------------------

    def record_executed_sale(
        self,
        *,
        trades: list[tuple[str, Decimal]],
        cash_account_id: str,
        net_cash_usd: Decimal,
        nonce: str | None = None,
    ) -> tuple[int, int, str, bool]:
        """Atomically decrement/delete sold lots and credit cash in a single SQLite transaction.

        Returns `(lots_deleted, lots_trimmed, cash_account_name, already_recorded)`.
        When `nonce` is provided and already present in `recorded_sales`, returns cleanly without
        mutating lots or crediting cash a second time (S2 idempotency).
        """
        self._ensure_initialized()
        clean_nonce = nonce.strip() if nonce else ""
        now = _utc_now_iso()
        with self._connect() as conn:
            if clean_nonce:
                existing = conn.execute(
                    "SELECT lots_deleted, lots_trimmed, cash_account_id "
                    "FROM recorded_sales WHERE nonce = ?",
                    (clean_nonce,),
                ).fetchone()
                if existing is not None:
                    acct_row = conn.execute(
                        "SELECT name FROM accounts WHERE id = ?",
                        (str(existing["cash_account_id"]),),
                    ).fetchone()
                    acct_name = str(acct_row["name"]) if acct_row else cash_account_id
                    return (
                        int(existing["lots_deleted"]),
                        int(existing["lots_trimmed"]),
                        acct_name,
                        True,
                    )

            acct_row = conn.execute(
                "SELECT id, name, tax_bucket, balance_usd FROM accounts WHERE id = ?",
                (cash_account_id,),
            ).fetchone()
            if acct_row is None or str(acct_row["tax_bucket"]) != TaxBucket.CASH_TREASURY.value:
                raise ValueError("Select a valid Cash / Treasury account to receive sale proceeds.")

            lots_deleted = 0
            lots_trimmed = 0
            for lot_id, shares in trades:
                if not lot_id or shares <= ZERO:
                    raise ValueError("Invalid lot or share count in trade payload.")
                lot_row = conn.execute(
                    "SELECT id, quantity, cost_basis_usd, current_value_usd "
                    "FROM tax_lots WHERE id = ?",
                    (lot_id,),
                ).fetchone()
                if lot_row is None:
                    continue
                qty = Decimal(str(lot_row["quantity"]))
                basis = Decimal(str(lot_row["cost_basis_usd"]))
                cur_val = Decimal(str(lot_row["current_value_usd"]))
                if shares >= qty - Decimal("0.0001"):
                    conn.execute("DELETE FROM tax_lots WHERE id = ?", (lot_id,))
                    lots_deleted += 1
                else:
                    rem_qty = qty - shares
                    ratio = rem_qty / qty
                    conn.execute(
                        """
                        UPDATE tax_lots
                        SET quantity = ?, cost_basis_usd = ?, current_value_usd = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            str(rem_qty),
                            str(quantize_cents(basis * ratio)),
                            str(quantize_cents(cur_val * ratio)),
                            now,
                            lot_id,
                        ),
                    )
                    lots_trimmed += 1

            if lots_deleted == 0 and lots_trimmed == 0:
                raise ValueError("None of the selected tax lots were found.")

            new_bal = quantize_cents(Decimal(str(acct_row["balance_usd"])) + net_cash_usd)
            conn.execute(
                "UPDATE accounts SET balance_usd = ?, updated_at = ? WHERE id = ?",
                (str(new_bal), now, cash_account_id),
            )
            if clean_nonce:
                conn.execute(
                    """
                    INSERT INTO recorded_sales (
                        nonce, cash_account_id, net_cash_usd,
                        lots_deleted, lots_trimmed, recorded_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        clean_nonce,
                        cash_account_id,
                        str(quantize_cents(net_cash_usd)),
                        lots_deleted,
                        lots_trimmed,
                        now,
                    ),
                )
            return lots_deleted, lots_trimmed, str(acct_row["name"]), False
