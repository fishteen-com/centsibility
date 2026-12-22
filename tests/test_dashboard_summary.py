"""Tests for the redesigned clean Dashboard view-model, routes, and strict CSP compliance."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from centsibility.config import TaxBucket, load_config
from centsibility.main import create_app
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    ProfileState,
    SpendingMode,
    SpendingState,
    UiAccount,
    UiTaxLot,
)
from centsibility.web.dashboard_summary import (
    DEFAULT_TARGET_BUFFER_MONTHS,
    build_dashboard_summary,
)
from centsibility.web.service import ScenarioOverrides, compute_plan_bundle
from scripts.generate_fixtures import (
    DEV_SYNTHETIC_UI_PASSPHRASE,
    generate_all_fixtures,
)
from tests._helpers import extract_csrf as _extract_csrf


def _seed_plan(
    db_path: Path,
    config_path: Path,
    *,
    cash_usd: Decimal = Decimal("80000.00"),
    extra_lots: list[UiTaxLot] | None = None,
) -> CentsibilityStore:
    cfg = load_config(config_path)
    store = CentsibilityStore(db_path)
    store.save_profile(
        ProfileState(
            household=cfg.household,
            primary_residence_ca=cfg.primary_residence_ca,
            foreign_rental_properties=list(cfg.foreign_rental_properties),
            aca_covered_ca=cfg.aca_covered_ca,
            retirement_strategy=cfg.retirement_strategy,
            simulation_assumptions=cfg.simulation_assumptions,
        )
    )
    balances_by_bucket = {
        TaxBucket.CASH_TREASURY: cash_usd,
        TaxBucket.TAXABLE_BROKERAGE: Decimal("300000.00"),
        TaxBucket.TRADITIONAL_401K: Decimal("820000.00"),
        TaxBucket.TRADITIONAL_IRA: Decimal("410000.00"),
        TaxBucket.ROTH_IRA: Decimal("265000.00"),
        TaxBucket.ROTH_401K: Decimal("120000.00"),
        TaxBucket.HSA: Decimal("64000.00"),
    }
    first_taxable_id: str | None = None
    for idx, acct in enumerate(cfg.accounts):
        if acct.tax_bucket is TaxBucket.TAXABLE_BROKERAGE and first_taxable_id is None:
            first_taxable_id = acct.id
        store.upsert_account(
            UiAccount(
                id=acct.id,
                name=acct.name,
                owner_id=acct.owner_id,
                tax_bucket=acct.tax_bucket,
                balance_usd=balances_by_bucket[acct.tax_bucket],
                lot_selection_strategy=acct.lot_selection_strategy,
                ca_treasury_exempt_pct=acct.ca_treasury_exempt_pct,
                dividend_yield=acct.dividend_yield,
                qualified_dividend_ratio=acct.qualified_dividend_ratio,
                rule_of_55_eligible=acct.rule_of_55_eligible,
                original_contributions_usd=acct.original_contributions_usd,
                conversion_cohorts=list(acct.conversion_cohorts),
                ca_hsa_cost_basis_usd=acct.ca_hsa_cost_basis_usd,
                annual_turnover_gain_rate=acct.annual_turnover_gain_rate,
                unreimbursed_medical_receipts_usd=acct.unreimbursed_medical_receipts_usd,
                asset_class_weights=dict(acct.asset_class_weights),
            ),
            sort_order=idx,
        )
    if first_taxable_id is not None:
        store.upsert_lot(
            UiTaxLot(
                id="lot_vti_core",
                account_id=first_taxable_id,
                symbol="VTI",
                acquired_date=date(2020, 3, 15),
                quantity=Decimal("1000"),
                cost_basis_usd=Decimal("180000.00"),
                current_price_usd=Decimal("280.00"),
                current_value_usd=Decimal("280000.00"),
            )
        )
        for lot in extra_lots or []:
            store.upsert_lot(lot.model_copy(update={"account_id": first_taxable_id}))
    store.save_spending(
        SpendingState(
            mode=SpendingMode.ESTIMATOR,
            monthly_essential_usd=Decimal("3200.00"),
            monthly_healthcare_usd=Decimal("400.00"),
            monthly_discretionary_usd=Decimal("1600.00"),
            monthly_ends_at_retirement_usd=Decimal("200.00"),
        )
    )
    return store


def test_dashboard_summary_net_worth_foreign_rental_and_next_steps(tmp_path: Path) -> None:
    manifest = generate_all_fixtures(tmp_path / "dash_fix", seed=2026, with_docker_secrets=False)
    db_path = tmp_path / "app" / "centsibility.db"
    as_of = date(2026, 11, 27)
    extra_lots = [
        # Tax-loss harvestable lot ($12,000 loss)
        UiTaxLot(
            id="lot_loss",
            account_id="placeholder",
            symbol="VXUS",
            acquired_date=date(2024, 1, 10),
            quantity=Decimal("1000"),
            cost_basis_usd=Decimal("72000.00"),
            current_price_usd=Decimal("60.00"),
            current_value_usd=Decimal("60000.00"),
        ),
        # Concentrated single stock (>15% of portfolio) & near long-term (20 days away)
        UiTaxLot(
            id="lot_nvda_conc",
            account_id="placeholder",
            symbol="NVDA",
            acquired_date=as_of - timedelta(days=345),
            quantity=Decimal("4000"),
            cost_basis_usd=Decimal("400000.00"),
            current_price_usd=Decimal("125.00"),
            current_value_usd=Decimal("500000.00"),
        ),
    ]
    store = _seed_plan(
        db_path, manifest.config_path, cash_usd=Decimal("80000.00"), extra_lots=extra_lots
    )
    scenario = ScenarioOverrides()
    bundle = compute_plan_bundle(scenario, db_path=db_path)
    summary = build_dashboard_summary(bundle, store=store, scenario=scenario, as_of=as_of)

    assert summary is not None
    assert summary.target_buffer_months == DEFAULT_TARGET_BUFFER_MONTHS == 18

    # Total Net Worth includes Investable + Primary Home Equity + Foreign Rental Estimated Equity
    assert summary.primary_home_equity_usd > Decimal("0")
    assert summary.foreign_rental_count > 0
    assert summary.foreign_rental_equity_usd > Decimal("0")
    assert summary.total_net_worth_usd == (
        summary.investable_portfolio_usd
        + summary.primary_home_equity_usd
        + summary.foreign_rental_equity_usd
    )

    # Foreign rental equity bucket slice is present and SVG bar segments span [0, 100]
    bucket_keys = {b.key for b in summary.net_worth_buckets}
    expected_keys = {
        "cash",
        "taxable",
        "traditional",
        "tax_free",
        "primary_home",
        "foreign_rental",
    }
    assert expected_keys <= bucket_keys
    assert sum((b.bar_width for b in summary.net_worth_buckets), Decimal("0")) == Decimal("100.00")
    assert sum((a.bar_width for a in summary.allocation_slices), Decimal("0")) == Decimal("100.00")

    # Cash buffer ($80k) is below 18 months -> withdrawal top-up action triggered
    assert summary.withdrawal_needed is True
    assert summary.withdrawal_plan.target_net_cash_to_raise_usd > Decimal("0")
    assert summary.withdrawal_lot_count > 0

    # Conditional alerts detect tax-loss harvesting, near-LT lot, and NVDA concentration (not VTI)
    alert_titles = [a.title for a in summary.alerts]
    assert any("Tax-Loss Harvest" in t for t in alert_titles)
    assert any("Long-Term Soon" in t for t in alert_titles)
    assert any("Concentrated Position: NVDA" in t for t in alert_titles)
    assert not any("VTI" in t for t in alert_titles)

    # Milestones sorted chronologically and capped cleanly
    assert len(summary.milestones) > 0
    years = [m.year for m in summary.milestones]
    assert years == sorted(years)
    assert summary.last_updated_date is not None


def test_dashboard_route_renders_clean_sections_csp_safe_and_scenario_reset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    manifest = generate_all_fixtures(tmp_path / "web_dash", seed=2026, with_docker_secrets=True)
    assert manifest.secrets_dir is not None
    db_path = tmp_path / "app" / "centsibility.db"
    _seed_plan(db_path, manifest.config_path, cash_usd=Decimal("80000.00"))

    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(db_path))
    monkeypatch.setenv("SECRETS_DIR", str(manifest.secrets_dir))
    monkeypatch.setenv("SECURE_COOKIES", "false")

    client = TestClient(create_app())
    login_csrf = _extract_csrf(client.get("/login").text)
    resp = client.post(
        "/login",
        data={"passphrase": DEV_SYNTHETIC_UI_PASSPHRASE, "csrf_token": login_csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    dash = client.get("/")
    assert dash.status_code == 200
    html = dash.text

    # Core sections render cleanly
    for expected in (
        "Plan Overview",
        "Current State",
        "Net Worth Today",
        "Starting Portfolio",
        "Cash Runway",
        "Net Worth by Bucket",
        "CA Primary Home Equity",
        "Foreign Rental Equity (Est.)",
        "Portfolio Asset Mix",
        "Next Steps",
        "1. Cash Buffer &amp; Withdrawal",
        "2.",
        "Roth Conversion",
        "ACA MAGI Headroom",
        "Upcoming Milestones",
        "Long-Term Plan Health",
        "SQLite (UI-Managed)",
    ):
        assert expected in html, f"Missing expected dashboard text: {expected}"

    # Strict CSP compliance: ZERO inline style= attributes and ZERO external https:// links
    assert "style=" not in html
    assert "https://" not in html

    # Infrastructure readiness badge spam hidden when plan is active and healthy
    assert "Secrets:" not in html

    # Activate a what-if scenario -> Dashboard displays active banner -> Reset clears it
    csrf = _extract_csrf(html)
    upd = client.post(
        "/scenarios/update",
        data={
            "csrf_token": csrf,
            "next_path": "/",
            "enhanced_8_5_cap": "true",
            "sell_home_year": "2032",
        },
        follow_redirects=True,
    )
    assert upd.status_code == 200
    assert "Active What-If Scenario:" in upd.text
    assert "Enhanced 8.5% ACA Cap" in upd.text
    assert "Sell Primary Home 2032" in upd.text

    reset_csrf = _extract_csrf(upd.text)
    reset_resp = client.post(
        "/scenarios/reset",
        data={"csrf_token": reset_csrf, "next_path": "/"},
        follow_redirects=True,
    )
    assert reset_resp.status_code == 200
    assert "Active What-If Scenario:" not in reset_resp.text
