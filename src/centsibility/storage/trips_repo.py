"""SQLite repository mixin for travel trips, trip tagging, and trip-review dismissals."""

from __future__ import annotations

import sqlite3
from datetime import date

from centsibility.storage.expense_repo import ExpenseRepositoryMixin
from centsibility.storage.models import EligibilityStatus, TravelTrip
from centsibility.storage.schema import _utc_now_iso


class TripsRepositoryMixin(ExpenseRepositoryMixin):
    """CRUD, batch tagging/untagging, renaming, and dismissal tracking for travel trips."""

    @staticmethod
    def _row_to_travel_trip(row: sqlite3.Row) -> TravelTrip:
        return TravelTrip(
            id=str(row["id"]),
            name=str(row["name"]),
            location=str(row["location"] or ""),
            start_date=date.fromisoformat(str(row["start_date"])),
            end_date=date.fromisoformat(str(row["end_date"])),
            notes=str(row["notes"] or ""),
        )


    # ------------------------------------------------------------------
    # Travel Trips (Date-Window Review & Batch Travel Reclassification)
    # ------------------------------------------------------------------

    def list_travel_trips(self) -> list[TravelTrip]:
        """Return saved trips ordered most recent first."""
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM travel_trips "
                "ORDER BY start_date DESC, end_date DESC, LOWER(name) ASC"
            ).fetchall()
            return [self._row_to_travel_trip(r) for r in rows]

    def get_travel_trip(self, trip_id: str) -> TravelTrip | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM travel_trips WHERE id = ?",
                (trip_id,),
            ).fetchone()
            return self._row_to_travel_trip(row) if row is not None else None

    def upsert_travel_trip(self, trip: TravelTrip) -> None:
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO travel_trips (
                    id, name, location, start_date, end_date, notes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    location = excluded.location,
                    start_date = excluded.start_date,
                    end_date = excluded.end_date,
                    notes = excluded.notes,
                    updated_at = excluded.updated_at
                """,
                (
                    trip.id,
                    trip.name.strip()[:120],
                    trip.location.strip()[:120],
                    trip.start_date.isoformat(),
                    trip.end_date.isoformat(),
                    trip.notes.strip()[:500],
                    now,
                ),
            )

    def delete_travel_trip(self, trip_id: str) -> bool:
        self._ensure_initialized()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM travel_trips WHERE id = ?", (trip_id,))
            return int(cur.rowcount) > 0

    def apply_trip_reclassifications(
        self,
        updates: list[tuple[str, str, EligibilityStatus]],
        *,
        trip_name_tag: str | None = None,
    ) -> int:
        """Atomically re-tag selected trip transactions as manual overrides.

        Each item in `updates` is `(tx_id, expense_type, eligible_expense)`. When
        `trip_name_tag` is provided, idempotently appends `[Trip: <name>]` to `comments`.
        """
        if not updates:
            return 0
        from centsibility.domain.expenses.trips import append_trip_comment_tag

        self._ensure_initialized()
        now = _utc_now_iso()
        changed = 0
        with self._connect() as conn:
            for tx_id, expense_type, eligible_expense in updates:
                clean_cat = " ".join(expense_type.strip().split())[:120]
                if not clean_cat:
                    continue
                row = conn.execute(
                    "SELECT comments FROM bank_transactions WHERE id = ? AND is_split_parent = 0",
                    (tx_id,),
                ).fetchone()
                if row is None:
                    continue
                existing_comments = str(row["comments"] or "")
                new_comments = (
                    append_trip_comment_tag(existing_comments, trip_name_tag)
                    if trip_name_tag
                    else existing_comments
                )
                cur = conn.execute(
                    """
                    UPDATE bank_transactions
                    SET expense_type = ?,
                        eligible_expense = ?,
                        comments = ?,
                        is_manual_override = 1,
                        updated_at = ?
                    WHERE id = ? AND is_split_parent = 0
                    """,
                    (clean_cat, eligible_expense.value, new_comments[:500], now, tx_id),
                )
                changed += int(cur.rowcount)
        return changed

    def untag_transaction_from_trip(self, tx_id: str, trip_name: str) -> bool:
        """Remove `[Trip: <trip_name>]` from a single transaction's comments."""
        from centsibility.domain.expenses.trips import remove_trip_comment_tag

        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT comments FROM bank_transactions WHERE id = ? AND is_split_parent = 0",
                (tx_id,),
            ).fetchone()
            if row is None:
                return False
            existing = str(row["comments"] or "")
            updated = remove_trip_comment_tag(existing, trip_name)
            if updated == existing:
                return False
            conn.execute(
                "UPDATE bank_transactions SET comments = ?, updated_at = ? WHERE id = ?",
                (updated, now, tx_id),
            )
            return True

    def rename_trip_comment_tags(self, old_name: str, new_name: str) -> int:
        """Update `[Trip: <old_name>]` -> `[Trip: <new_name>]` across tagged transactions."""
        from centsibility.domain.expenses.trips import rename_trip_comment_tag, trip_comment_tag

        old_tag = trip_comment_tag(old_name)
        new_tag = trip_comment_tag(new_name)
        if not old_tag or not new_tag or old_tag.lower() == new_tag.lower():
            return 0
        self._ensure_initialized()
        now = _utc_now_iso()
        changed = 0
        like_pat = f"%{self._escape_like(old_tag)}%"
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, comments FROM bank_transactions "
                "WHERE LOWER(comments) LIKE LOWER(?) ESCAPE '\\'",
                (like_pat,),
            ).fetchall()
            for r in rows:
                existing = str(r["comments"] or "")
                updated = rename_trip_comment_tag(existing, old_name, new_name)
                if updated != existing:
                    conn.execute(
                        "UPDATE bank_transactions SET comments = ?, updated_at = ? WHERE id = ?",
                        (updated, now, str(r["id"])),
                    )
                    changed += 1
        return changed


    # ------------------------------------------------------------------
    # Trip Dismissed Candidates ("Not This Trip")
    # ------------------------------------------------------------------

    def list_dismissed_trip_tx_ids(self, trip_id: str | None = None) -> dict[str, set[str]]:
        """Return `{trip_id: {tx_id, ...}}` for transactions dismissed from Trip Review."""
        self._ensure_initialized()
        result: dict[str, set[str]] = {}
        with self._connect() as conn:
            if trip_id is not None:
                rows = conn.execute(
                    "SELECT trip_id, tx_id FROM trip_dismissed_txs WHERE trip_id = ?",
                    (trip_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT trip_id, tx_id FROM trip_dismissed_txs").fetchall()
            for r in rows:
                result.setdefault(str(r["trip_id"]), set()).add(str(r["tx_id"]))
        return result

    def dismiss_trip_transactions(self, trip_id: str, tx_ids: list[str]) -> int:
        """Mark candidate transaction IDs as 'Not This Trip' so they stop appearing in review."""
        self._ensure_initialized()
        cleaned = [tid.strip() for tid in tx_ids if tid.strip()]
        if not cleaned:
            return 0
        now = _utc_now_iso()
        added = 0
        with self._connect() as conn:
            for tid in cleaned:
                cur = conn.execute(
                    "INSERT OR IGNORE INTO trip_dismissed_txs (trip_id, tx_id, dismissed_at) "
                    "VALUES (?, ?, ?)",
                    (trip_id, tid, now),
                )
                added += cur.rowcount
        return added

    def clear_dismissed_trip_transactions(self, trip_id: str) -> int:
        """Restore all dismissed candidates for `trip_id`."""
        self._ensure_initialized()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM trip_dismissed_txs WHERE trip_id = ?", (trip_id,))
            return cur.rowcount

