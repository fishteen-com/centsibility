"""SQLite repository mixin for household profile, accounts, spending, and plan snapshots."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from decimal import Decimal
from typing import Any

from centsibility.config import (
    CentsibilityConfig,
    InflationCurve,
    LotSelectionStrategy,
    RothConversionCohortConfig,
    SpendingBehavior,
    TaxBucket,
)
from centsibility.domain.liquidity_gate import TaxableLotState
from centsibility.money import ZERO, quantize_cents
from centsibility.simulation.deterministic import NonHousingSpendingProfile
from centsibility.storage.holdings_repo import HoldingsRepositoryMixin
from centsibility.storage.models import (
    PlanExportSnapshot,
    ProfileState,
    SetupProgress,
    SpendingEndOnDateItem,
    SpendingItem,
    SpendingMode,
    SpendingPeriod,
    SpendingState,
    UiAccount,
    assemble_domain_config,
)
from centsibility.storage.schema import _utc_now_iso


class PlanRepositoryMixin(HoldingsRepositoryMixin):
    """CRUD for profile settings, accounts, Roth cohorts, spending, and JSON backup/restore."""

    # ------------------------------------------------------------------
    # Module 1: Profile (Household, Home, Foreign Rental, ACA, Strategy)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_profile_tx(conn: sqlite3.Connection) -> ProfileState | None:
        row = conn.execute("SELECT payload_json FROM profile_settings WHERE id = 1").fetchone()
        if row is None:
            return None
        return ProfileState.model_validate_json(row["payload_json"])

    def get_profile(self) -> ProfileState | None:
        self._ensure_initialized()
        with self._connect() as conn:
            return self._get_profile_tx(conn)

    def save_profile(self, profile: ProfileState) -> None:
        self._ensure_initialized()
        payload = profile.model_dump_json()
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO profile_settings (id, payload_json, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (payload, now),
            )

    # ------------------------------------------------------------------
    # Module 2: Accounts & Balances (+ Batched Roth Conversion Cohorts)
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_account(
        row: sqlite3.Row, cohorts: list[RothConversionCohortConfig]
    ) -> UiAccount:
        raw_weights: dict[str, Any] = json.loads(row["asset_class_weights_json"])
        weights = {str(k): Decimal(str(v)) for k, v in raw_weights.items()}
        return UiAccount(
            id=row["id"],
            name=row["name"],
            owner_id=row["owner_id"],
            tax_bucket=TaxBucket(row["tax_bucket"]),
            balance_usd=Decimal(row["balance_usd"]),
            lot_selection_strategy=LotSelectionStrategy(row["lot_selection_strategy"]),
            ca_treasury_exempt_pct=Decimal(row["ca_treasury_exempt_pct"]),
            dividend_yield=Decimal(row["dividend_yield"]),
            qualified_dividend_ratio=Decimal(row["qualified_dividend_ratio"]),
            rule_of_55_eligible=bool(row["rule_of_55_eligible"]),
            original_contributions_usd=Decimal(row["original_contributions_usd"]),
            conversion_cohorts=cohorts,
            ca_hsa_cost_basis_usd=Decimal(row["ca_hsa_cost_basis_usd"]),
            annual_turnover_gain_rate=Decimal(row["annual_turnover_gain_rate"]),
            unreimbursed_medical_receipts_usd=Decimal(row["unreimbursed_medical_receipts_usd"]),
            asset_class_weights=weights,
            is_closed=bool(row["is_closed"]),
        )

    def _list_accounts_tx(
        self, conn: sqlite3.Connection, *, include_closed: bool = False
    ) -> list[UiAccount]:
        where = "" if include_closed else "WHERE COALESCE(is_closed, 0) = 0"
        rows = conn.execute(
            f"SELECT * FROM accounts {where} ORDER BY sort_order ASC, name ASC, id ASC"  # noqa: S608
        ).fetchall()
        if not rows:
            return []
        # Single batched query for all Roth conversion cohorts (eliminates N+1)
        cohorts_by_acct: dict[str, list[RothConversionCohortConfig]] = {}
        cohort_rows = conn.execute(
            """
            SELECT account_id, tax_year, taxable_converted_usd, nontaxable_converted_usd
            FROM roth_conversion_cohorts
            ORDER BY tax_year ASC, id ASC
            """
        ).fetchall()
        for c in cohort_rows:
            cohorts_by_acct.setdefault(str(c["account_id"]), []).append(
                RothConversionCohortConfig(
                    tax_year=int(c["tax_year"]),
                    taxable_converted_usd=Decimal(c["taxable_converted_usd"]),
                    nontaxable_converted_usd=Decimal(c["nontaxable_converted_usd"]),
                )
            )
        return [self._row_to_account(r, cohorts_by_acct.get(str(r["id"]), [])) for r in rows]

    def list_accounts(self, *, include_closed: bool = False) -> list[UiAccount]:
        self._ensure_initialized()
        with self._connect() as conn:
            return self._list_accounts_tx(conn, include_closed=include_closed)

    def get_account(self, account_id: str) -> UiAccount | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM accounts WHERE id = ?",
                (account_id,),
            ).fetchone()
            if row is None:
                return None
            cohort_rows = conn.execute(
                """
                SELECT tax_year, taxable_converted_usd, nontaxable_converted_usd
                FROM roth_conversion_cohorts
                WHERE account_id = ?
                ORDER BY tax_year ASC, id ASC
                """,
                (row["id"],),
            ).fetchall()
            cohorts = [
                RothConversionCohortConfig(
                    tax_year=int(c["tax_year"]),
                    taxable_converted_usd=Decimal(c["taxable_converted_usd"]),
                    nontaxable_converted_usd=Decimal(c["nontaxable_converted_usd"]),
                )
                for c in cohort_rows
            ]
            return self._row_to_account(row, cohorts)

    def upsert_account(
        self,
        account: UiAccount,
        *,
        sort_order: int = 0,
        touch_sync: bool = True,
        sync_source: str = "manual",
    ) -> None:
        self._ensure_initialized()
        now = _utc_now_iso()
        weights_json = json.dumps({k: str(v) for k, v in account.asset_class_weights.items()})
        with self._connect() as conn:
            self._upsert_account_tx(
                conn,
                account,
                sort_order=sort_order,
                now=now,
                weights_json=weights_json,
                touch_sync=touch_sync,
                sync_source=sync_source,
            )

    def _upsert_account_tx(
        self,
        conn: sqlite3.Connection,
        account: UiAccount,
        *,
        sort_order: int,
        now: str,
        weights_json: str,
        touch_sync: bool = True,
        sync_source: str = "manual",
    ) -> None:
        sync_update_sql = (
            "last_synced_at = excluded.last_synced_at,\n"
            "                last_synced_source = excluded.last_synced_source,\n"
            "                updated_at = excluded.updated_at"
            if touch_sync
            else "last_synced_at = COALESCE(accounts.last_synced_at, accounts.updated_at)"
        )
        conn.execute(
            f"""
            INSERT INTO accounts (
                id, name, owner_id, tax_bucket, balance_usd,
                lot_selection_strategy, ca_treasury_exempt_pct,
                dividend_yield, qualified_dividend_ratio, rule_of_55_eligible,
                original_contributions_usd, ca_hsa_cost_basis_usd,
                annual_turnover_gain_rate, unreimbursed_medical_receipts_usd,
                asset_class_weights_json, sort_order, is_closed,
                last_synced_at, last_synced_source, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = excluded.name,
                owner_id = excluded.owner_id,
                tax_bucket = excluded.tax_bucket,
                balance_usd = excluded.balance_usd,
                lot_selection_strategy = excluded.lot_selection_strategy,
                ca_treasury_exempt_pct = excluded.ca_treasury_exempt_pct,
                dividend_yield = excluded.dividend_yield,
                qualified_dividend_ratio = excluded.qualified_dividend_ratio,
                rule_of_55_eligible = excluded.rule_of_55_eligible,
                original_contributions_usd = excluded.original_contributions_usd,
                ca_hsa_cost_basis_usd = excluded.ca_hsa_cost_basis_usd,
                annual_turnover_gain_rate = excluded.annual_turnover_gain_rate,
                unreimbursed_medical_receipts_usd = excluded.unreimbursed_medical_receipts_usd,
                asset_class_weights_json = excluded.asset_class_weights_json,
                sort_order = excluded.sort_order,
                is_closed = excluded.is_closed,
                {sync_update_sql}
            """,  # noqa: S608
            (
                account.id,
                account.name,
                account.owner_id,
                account.tax_bucket.value,
                str(quantize_cents(account.balance_usd)),
                account.lot_selection_strategy.value,
                str(account.ca_treasury_exempt_pct),
                str(account.dividend_yield),
                str(account.qualified_dividend_ratio),
                1 if account.rule_of_55_eligible else 0,
                str(quantize_cents(account.original_contributions_usd)),
                str(quantize_cents(account.ca_hsa_cost_basis_usd)),
                str(account.annual_turnover_gain_rate),
                str(quantize_cents(account.unreimbursed_medical_receipts_usd)),
                weights_json,
                sort_order,
                1 if account.is_closed else 0,
                now,
                sync_source,
                now,
            ),
        )
        conn.execute("DELETE FROM roth_conversion_cohorts WHERE account_id = ?", (account.id,))
        for cohort in account.conversion_cohorts:
            conn.execute(
                """
                INSERT INTO roth_conversion_cohorts (
                    account_id, tax_year, taxable_converted_usd, nontaxable_converted_usd
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    account.id,
                    cohort.tax_year,
                    str(quantize_cents(cohort.taxable_converted_usd)),
                    str(quantize_cents(cohort.nontaxable_converted_usd)),
                ),
            )

    def update_account_dividend_yield(self, account_id: str, dividend_yield: Decimal) -> bool:
        """Update only `dividend_yield` (used by live price refresh; never touches sync dates)."""
        self._ensure_initialized()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE accounts SET dividend_yield = ? WHERE id = ?",
                (str(dividend_yield), account_id),
            )
            return cur.rowcount > 0

    def delete_account(self, account_id: str) -> bool:
        self._ensure_initialized()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
            return cur.rowcount > 0

    def account_last_synced_map(self) -> dict[str, tuple[str, str]]:
        """Return `{account_id: (iso_timestamp, source)}` for real balance/CSV syncs only."""
        self._ensure_initialized()
        with self._connect() as conn:
            acct_rows = conn.execute(
                "SELECT id, COALESCE(last_synced_at, updated_at) AS ts, "
                "COALESCE(NULLIF(last_synced_source, ''), 'manual') AS src "
                "FROM accounts"
            ).fetchall()
        return {str(r["id"]): (str(r["ts"]), str(r["src"])) for r in acct_rows}

    def touch_account_synced(self, account_id: str, *, source: str = "manual") -> bool:
        """Refresh `accounts.last_synced_at` to now without altering balances or settings."""
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE accounts SET last_synced_at = ?, last_synced_source = ?, updated_at = ? "
                "WHERE id = ?",
                (now, source, now, account_id),
            )
            return cur.rowcount > 0

    def set_account_closed(self, account_id: str, *, closed: bool) -> bool:
        """Mark an account as closed (excluded from active portfolio/warnings) or reopen it."""
        self._ensure_initialized()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE accounts SET is_closed = ?, updated_at = ? WHERE id = ?",
                (1 if closed else 0, _utc_now_iso(), account_id),
            )
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Module 4: Spending (Monthly Estimator + Optional Itemized Rows)
    # ------------------------------------------------------------------

    @staticmethod
    def _get_spending_tx(conn: sqlite3.Connection) -> SpendingState | None:
        row = conn.execute("SELECT * FROM spending_settings WHERE id = 1").fetchone()
        item_rows = conn.execute(
            "SELECT * FROM spending_items ORDER BY sort_order ASC, name ASC, id ASC"
        ).fetchall()
        if row is None and not item_rows:
            return None

        items = [
            SpendingItem(
                id=r["id"],
                name=r["name"],
                behavior=SpendingBehavior(r["behavior"]),
                amount_usd=Decimal(r["amount_usd"]),
                period=SpendingPeriod(r["period"]),
                inflation_curve=InflationCurve(r["inflation_curve"]),
                end_date=date.fromisoformat(r["end_date"]) if r["end_date"] else None,
            )
            for r in item_rows
        ]

        if row is None:
            return SpendingState(mode=SpendingMode.ITEMIZED, items=items)

        raw_ends: list[dict[str, Any]] = json.loads(row["ends_on_date_json"])
        ends_items = [SpendingEndOnDateItem.model_validate(entry) for entry in raw_ends]
        return SpendingState(
            mode=SpendingMode(row["mode"]),
            monthly_essential_usd=Decimal(row["monthly_essential_usd"]),
            monthly_healthcare_usd=Decimal(row["monthly_healthcare_usd"]),
            monthly_discretionary_usd=Decimal(row["monthly_discretionary_usd"]),
            monthly_ends_at_retirement_usd=Decimal(row["monthly_ends_at_retirement_usd"]),
            ends_on_date_items=ends_items,
            items=items,
        )

    def get_spending(self) -> SpendingState | None:
        self._ensure_initialized()
        with self._connect() as conn:
            return self._get_spending_tx(conn)

    @staticmethod
    def _save_spending_tx(conn: sqlite3.Connection, state: SpendingState, *, now: str) -> None:
        ends_json = json.dumps(
            [
                {
                    "id": e.id,
                    "name": e.name,
                    "monthly_usd": str(quantize_cents(e.monthly_usd)),
                    "end_date": e.end_date.isoformat(),
                }
                for e in state.ends_on_date_items
            ]
        )
        conn.execute(
            """
            INSERT INTO spending_settings (
                id, mode, monthly_essential_usd, monthly_healthcare_usd,
                monthly_discretionary_usd, monthly_ends_at_retirement_usd,
                ends_on_date_json, updated_at
            ) VALUES (1, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                mode = excluded.mode,
                monthly_essential_usd = excluded.monthly_essential_usd,
                monthly_healthcare_usd = excluded.monthly_healthcare_usd,
                monthly_discretionary_usd = excluded.monthly_discretionary_usd,
                monthly_ends_at_retirement_usd = excluded.monthly_ends_at_retirement_usd,
                ends_on_date_json = excluded.ends_on_date_json,
                updated_at = excluded.updated_at
            """,
            (
                state.mode.value,
                str(quantize_cents(state.monthly_essential_usd)),
                str(quantize_cents(state.monthly_healthcare_usd)),
                str(quantize_cents(state.monthly_discretionary_usd)),
                str(quantize_cents(state.monthly_ends_at_retirement_usd)),
                ends_json,
                now,
            ),
        )
        conn.execute("DELETE FROM spending_items")
        for idx, item in enumerate(state.items):
            conn.execute(
                """
                INSERT INTO spending_items (
                    id, name, behavior, amount_usd, period,
                    inflation_curve, end_date, sort_order, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.id,
                    item.name,
                    item.behavior.value,
                    str(quantize_cents(item.amount_usd)),
                    item.period.value,
                    item.inflation_curve.value,
                    item.end_date.isoformat() if item.end_date else None,
                    idx,
                    now,
                ),
            )

    def save_spending(self, state: SpendingState) -> None:
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            self._save_spending_tx(conn, state, now=now)

    # ------------------------------------------------------------------
    # Readiness, Assembly & Single-Transaction JSON Backup / Restore
    # ------------------------------------------------------------------

    def get_setup_progress(self) -> SetupProgress:
        self._ensure_initialized()
        with self._connect() as conn:
            profile = self._get_profile_tx(conn)
            accounts = self._list_accounts_tx(conn)
            lots = self._list_lots_tx(conn)
            spending = self._get_spending_tx(conn)
        has_taxable = any(a.tax_bucket is TaxBucket.TAXABLE_BROKERAGE for a in accounts)
        return SetupProgress(
            profile_done=profile is not None,
            accounts_done=len(accounts) > 0,
            lots_count=len(lots),
            has_taxable_accounts=has_taxable,
            spending_done=spending is not None and spending.is_configured,
        )

    def build_simulation_inputs(
        self,
    ) -> tuple[
        CentsibilityConfig,
        dict[str, Decimal],
        tuple[TaxableLotState, ...],
        NonHousingSpendingProfile,
    ] | None:
        """Assemble validated engine inputs purely from SQLite, or None if setup is incomplete."""
        profile = self.get_profile()
        accounts = self.list_accounts()
        spending = self.get_spending()
        if profile is None or not accounts or spending is None or not spending.is_configured:
            return None

        lots_list = self.list_lots()
        lots_div_by_acct = self.lots_dividend_yield_by_account()
        lots_val_by_acct: dict[str, Decimal] = {}
        for lot in lots_list:
            lots_val_by_acct[lot.account_id] = quantize_cents(
                lots_val_by_acct.get(lot.account_id, ZERO) + lot.current_value_usd
            )

        effective_accounts = [
            acct.model_copy(update={"dividend_yield": lots_div_by_acct[acct.id]})
            if (acct.tax_bucket is TaxBucket.TAXABLE_BROKERAGE and acct.id in lots_div_by_acct)
            else acct
            for acct in accounts
        ]
        cfg = assemble_domain_config(profile, effective_accounts)
        positions_by_acct = self.positions_value_by_account()
        balances = {
            acct.id: quantize_cents(
                lots_val_by_acct.get(acct.id, positions_by_acct.get(acct.id, acct.balance_usd))
            )
            for acct in effective_accounts
        }
        lots = tuple(lot.to_taxable_lot_state() for lot in lots_list)
        spending_profile = spending.to_spending_profile()
        return cfg, balances, lots, spending_profile

    def export_snapshot(self) -> PlanExportSnapshot:
        """Export the complete SQLite plan state consistently within a single read transaction."""
        self._ensure_initialized()
        with self._connect() as conn:
            return PlanExportSnapshot(
                schema_version=1,
                profile=self._get_profile_tx(conn),
                accounts=self._list_accounts_tx(conn),
                lots=self._list_lots_tx(conn),
                positions=self._list_positions_tx(conn),
                spending=self._get_spending_tx(conn),
            )

    def import_snapshot(self, snapshot: PlanExportSnapshot) -> None:
        """Atomically replace all SQLite plan tables from a validated `PlanExportSnapshot`."""
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute("DELETE FROM account_positions")
            conn.execute("DELETE FROM tax_lots")
            conn.execute("DELETE FROM roth_conversion_cohorts")
            conn.execute("DELETE FROM accounts")
            conn.execute("DELETE FROM spending_items")
            conn.execute("DELETE FROM spending_settings")
            conn.execute("DELETE FROM profile_settings")

            if snapshot.profile is not None:
                conn.execute(
                    "INSERT INTO profile_settings (id, payload_json, updated_at) VALUES (1, ?, ?)",
                    (snapshot.profile.model_dump_json(), now),
                )

            for idx, acct in enumerate(snapshot.accounts):
                weights_json = json.dumps({k: str(v) for k, v in acct.asset_class_weights.items()})
                self._upsert_account_tx(
                    conn, acct, sort_order=idx, now=now, weights_json=weights_json
                )

            for lot in snapshot.lots:
                self._upsert_lot_tx(conn, lot, now=now)

            for pos in snapshot.positions:
                self._upsert_position_tx(conn, pos, now=now)

            if snapshot.spending is not None:
                self._save_spending_tx(conn, snapshot.spending, now=now)
