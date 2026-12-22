"""Tests for Phase 7A SQLite persistence layer and zero-fallback plan orchestration."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from centsibility.config import (
    InflationCurve,
    RothConversionCohortConfig,
    SpendingBehavior,
    TaxBucket,
    load_config,
)
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    PlanExportSnapshot,
    ProfileState,
    SpendingEndOnDateItem,
    SpendingItem,
    SpendingMode,
    SpendingPeriod,
    SpendingState,
    UiAccount,
    UiTaxLot,
)
from centsibility.web.service import compute_plan_bundle


def _sample_profile(config_path: Path) -> ProfileState:
    cfg = load_config(config_path)
    return ProfileState(
        household=cfg.household,
        primary_residence_ca=cfg.primary_residence_ca,
        foreign_rental_properties=list(cfg.foreign_rental_properties),
        aca_covered_ca=cfg.aca_covered_ca,
        retirement_strategy=cfg.retirement_strategy,
        simulation_assumptions=cfg.simulation_assumptions,
    )


def test_empty_db_returns_setup_required_with_zero_fallbacks(tmp_path: Path) -> None:
    db_path = tmp_path / "app" / "centsibility.db"
    store = CentsibilityStore(db_path)
    progress = store.get_setup_progress()

    assert progress.profile_done is False
    assert progress.accounts_done is False
    assert progress.spending_done is False
    assert progress.is_ready_to_simulate is False
    assert len(progress.missing_steps) == 3

    bundle = compute_plan_bundle(db_path=db_path)
    assert bundle.data_source_label == "Setup Required"
    assert bundle.deterministic is None
    assert bundle.error is None


def test_sqlite_full_crud_exact_decimals_and_snapshot_roundtrip(
    tmp_path: Path, synthetic_env
) -> None:
    db_path = tmp_path / "app" / "centsibility.db"
    store = CentsibilityStore(db_path)

    # 1. Profile
    profile = _sample_profile(synthetic_env.config_path)
    store.save_profile(profile)
    loaded_profile = store.get_profile()
    assert loaded_profile == profile

    # 2. Accounts + Roth Cohorts
    cash = UiAccount(
        id="acct_cash",
        name="Treasury Money Market",
        owner_id="primary",
        tax_bucket=TaxBucket.CASH_TREASURY,
        balance_usd=Decimal("125432.19"),
        ca_treasury_exempt_pct=Decimal("0.985"),
        asset_class_weights={"cash_treasury": Decimal("1.00")},
    )
    brokerage = UiAccount(
        id="acct_taxable",
        name="Joint Taxable",
        owner_id="primary",
        tax_bucket=TaxBucket.TAXABLE_BROKERAGE,
        balance_usd=Decimal("310000.00"),
        dividend_yield=Decimal("0.0175"),
        qualified_dividend_ratio=Decimal("0.88"),
        asset_class_weights={"us_equity": Decimal("0.75"), "intl_equity": Decimal("0.25")},
    )
    roth = UiAccount(
        id="acct_roth",
        name="Primary Roth IRA",
        owner_id="primary",
        tax_bucket=TaxBucket.ROTH_IRA,
        balance_usd=Decimal("180500.50"),
        original_contributions_usd=Decimal("72000.00"),
        conversion_cohorts=[
            RothConversionCohortConfig(
                tax_year=2024,
                taxable_converted_usd=Decimal("40000.00"),
                nontaxable_converted_usd=Decimal("0.00"),
            )
        ],
        asset_class_weights={"us_equity": Decimal("1.00")},
    )
    store.upsert_account(cash, sort_order=0)
    store.upsert_account(brokerage, sort_order=1)
    store.upsert_account(roth, sort_order=2)

    loaded_accounts = store.list_accounts()
    assert [a.id for a in loaded_accounts] == ["acct_cash", "acct_taxable", "acct_roth"]
    assert loaded_accounts[0].balance_usd == Decimal("125432.19")
    assert loaded_accounts[2].conversion_cohorts[0].tax_year == 2024

    # 3. Taxable Lots
    lot = UiTaxLot(
        id="lot_1",
        account_id="acct_taxable",
        symbol="vti",
        acquired_date=date(2019, 6, 1),
        quantity=Decimal("1000.125"),
        cost_basis_usd=Decimal("150000.25"),
        current_price_usd=Decimal("310.00"),
        current_value_usd=Decimal("310038.75"),
    )
    store.upsert_lot(lot)
    lots = store.list_lots(account_id="acct_taxable")
    assert len(lots) == 1
    assert lots[0].symbol == "VTI"
    assert lots[0].quantity == Decimal("1000.125")
    assert lots[0].cost_basis_usd == Decimal("150000.25")

    # 4. Spending — Quick Monthly Estimator
    spending = SpendingState(
        mode=SpendingMode.ESTIMATOR,
        monthly_essential_usd=Decimal("3500.00"),
        monthly_healthcare_usd=Decimal("450.00"),
        monthly_discretionary_usd=Decimal("1800.00"),
        monthly_ends_at_retirement_usd=Decimal("250.00"),
        ends_on_date_items=[
            SpendingEndOnDateItem(
                id="tuition_1",
                name="College Tuition",
                monthly_usd=Decimal("1000.00"),
                end_date=date(2035, 6, 1),
            )
        ],
    )
    store.save_spending(spending)
    loaded_spending = store.get_spending()
    assert loaded_spending == spending
    prof = loaded_spending.to_spending_profile()
    assert prof.essential_ongoing_usd == Decimal("47400.00")
    assert prof.discretionary_ongoing_usd == Decimal("21600.00")
    assert prof.ends_at_retirement_usd == Decimal("3000.00")
    assert prof.dated_expenses == (("College Tuition", Decimal("12000.00"), date(2035, 6, 1)),)

    # Full simulation runs purely from SQLite
    bundle = compute_plan_bundle(db_path=db_path)
    assert bundle.data_source_label == "SQLite (UI-Managed)"
    assert bundle.deterministic is not None
    assert bundle.shiller is not None
    assert bundle.monte_carlo is not None
    assert bundle.setup_progress is not None
    assert bundle.setup_progress.is_ready_to_simulate is True
    assert bundle.setup_progress.total_completed_count == 4

    # JSON snapshot backup & restore into a brand-new DB
    snapshot = store.export_snapshot()
    raw_json = snapshot.model_dump_json()
    restored_snapshot = PlanExportSnapshot.model_validate_json(raw_json)

    db_path_2 = tmp_path / "restored" / "centsibility.db"
    store2 = CentsibilityStore(db_path_2)
    store2.import_snapshot(restored_snapshot)
    assert store2.export_snapshot() == snapshot

    # Itemized spending mode + cascade lot deletion on account delete
    itemized = SpendingState(
        mode=SpendingMode.ITEMIZED,
        items=[
            SpendingItem(
                id="sp_groceries",
                name="Groceries",
                behavior=SpendingBehavior.ESSENTIAL_ONGOING,
                amount_usd=Decimal("1200.00"),
                period=SpendingPeriod.MONTHLY,
                inflation_curve=InflationCurve.CPI,
            ),
            SpendingItem(
                id="sp_travel",
                name="Annual Travel",
                behavior=SpendingBehavior.DISCRETIONARY_ONGOING,
                amount_usd=Decimal("12000.00"),
                period=SpendingPeriod.ANNUAL,
                inflation_curve=InflationCurve.CPI,
            ),
        ],
    )
    store2.save_spending(itemized)
    reloaded_itemized = store2.get_spending()
    assert reloaded_itemized is not None
    item_prof = reloaded_itemized.to_spending_profile()
    assert item_prof.essential_ongoing_usd == Decimal("14400.00")
    assert item_prof.discretionary_ongoing_usd == Decimal("12000.00")

    assert store2.delete_account("acct_taxable") is True
    assert store2.list_lots(account_id="acct_taxable") == []


def test_lot_dedup_by_account_and_lot_number_and_scoped_merge(tmp_path: Path) -> None:
    store = CentsibilityStore(tmp_path / "dedup.db")
    for acct_id in ("acct_a", "acct_b"):
        store.upsert_account(
            UiAccount(
                id=acct_id,
                name=f"Brokerage {acct_id}",
                owner_id="primary",
                tax_bucket=TaxBucket.TAXABLE_BROKERAGE,
                balance_usd=Decimal("100000.00"),
                asset_class_weights={"us_equity": Decimal("1.00")},
            )
        )

    # Same lot_number in TWO different accounts stays separate (dedup is per-account!)
    lot_a = UiTaxLot(
        id="la1",
        account_id="acct_a",
        symbol="VTI",
        lot_number="L-100",
        acquired_date=date(2022, 1, 10),
        quantity=Decimal("100"),
        cost_basis_usd=Decimal("20000.00"),
        current_value_usd=Decimal("25000.00"),
    )
    lot_b = lot_a.model_copy(update={"id": "lb1", "account_id": "acct_b"})
    assert store.upsert_lot_dedup(lot_a)[1] == "created"
    assert store.upsert_lot_dedup(lot_b)[1] == "created"
    assert len(store.list_lots()) == 2

    # Same account + same lot_number with updated quantity/value merges in place
    updated_a = lot_a.model_copy(
        update={"id": "la_new_id", "quantity": Decimal("80"), "current_value_usd": Decimal("22000")}
    )
    saved, action = store.upsert_lot_dedup(updated_a)
    assert action == "deduplicated"
    assert saved.id == "la1"
    assert len(store.list_lots(account_id="acct_a")) == 1
    assert store.list_lots(account_id="acct_a")[0].quantity == Decimal("80")

    # Add VXUS to acct_a, then run ticker-scoped full sync on VTI => VXUS must NOT be deleted
    store.upsert_lot_dedup(
        UiTaxLot(
            id="vx1",
            account_id="acct_a",
            symbol="VXUS",
            acquired_date=date(2023, 5, 1),
            quantity=Decimal("200"),
            cost_basis_usd=Decimal("11000.00"),
            current_value_usd=Decimal("12000.00"),
        )
    )
    summary = store.merge_account_lots(
        "acct_a",
        [
            UiTaxLot(
                id="vti_fresh",
                account_id="acct_a",
                symbol="VTI",
                lot_number="L-200",
                acquired_date=date(2024, 2, 1),
                quantity=Decimal("50"),
                cost_basis_usd=Decimal("12500.00"),
                current_value_usd=Decimal("14000.00"),
            )
        ],
        scope_symbol="VTI",
        remove_missing=True,
    )
    assert summary.added == 1
    assert summary.removed == 1
    remaining_syms = sorted(lot.symbol for lot in store.list_lots(account_id="acct_a"))
    assert remaining_syms == ["VTI", "VXUS"]


def test_bank_transaction_search_escapes_sql_like_wildcards(tmp_path: Path) -> None:
    """Searching for literal `%` or `_` must not match arbitrary SQL LIKE wildcards."""
    from centsibility.storage.models import AccountKind, BankTransaction

    store = CentsibilityStore(tmp_path / "like_escape.db")
    store.init_db()
    store.insert_bank_transactions(
        [
            BankTransaction(
                id="tx-pct",
                tax_year=2026,
                source_bank="chase",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 3, 1),
                description="100% Organic Market",
                withdrawals_usd=Decimal("50.00"),
                import_fingerprint="fp-pct",
            ),
            BankTransaction(
                id="tx-1000",
                tax_year=2026,
                source_bank="chase",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 3, 2),
                description="1000 Oak St Bakery",
                withdrawals_usd=Decimal("25.00"),
                import_fingerprint="fp-1000",
            ),
        ]
    )
    list_hits = store.list_bank_transactions(search="100%")
    assert [t.id for t in list_hits] == ["tx-pct"]
    page_hits, total, _w, _d, _u = store.query_bank_transactions(search="100%")
    assert total == 1
    assert [t.id for t in page_hits] == ["tx-pct"]
