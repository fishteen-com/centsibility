"""End-to-end tests for OSS UI expansions (Waves 1–5)."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from centsibility.config import TaxBucket
from centsibility.main import create_app
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    AccountKind,
    BankTransaction,
    SpendBucket,
    UiAccount,
    UiPosition,
    UiTaxLot,
)


def _extract_csrf(html: str) -> str:
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert m is not None, "CSRF token not found in HTML"
    return m.group(1)


def _make_first_run_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[TestClient, Path]:
    db_path = tmp_path / "app" / "centsibility.db"
    empty_secrets = tmp_path / "empty_secrets"
    empty_secrets.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(db_path))
    monkeypatch.setenv("SECRETS_DIR", str(empty_secrets))
    monkeypatch.setenv("SECURE_COOKIES", "false")
    return TestClient(create_app()), db_path


def test_first_run_auth_demo_loader_and_planning_hubs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, _ = _make_first_run_client(monkeypatch, tmp_path)

    # First-run /login prompts to create a passphrase
    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert "Create Passphrase" in login_page.text
    csrf = _extract_csrf(login_page.text)

    # Create passphrase & auto-sign-in
    setup_resp = client.post(
        "/login/setup",
        data={
            "csrf_token": csrf,
            "passphrase": "my-secure-passphrase-2026",
            "confirm_passphrase": "my-secure-passphrase-2026",
        },
        follow_redirects=True,
    )
    assert setup_resp.status_code == 200
    assert "Try with Sample Household" in setup_resp.text

    # 1-Click Demo Household loader unlocks Dashboard, Real Estate Hub, and SVG Simulations
    dash_csrf = _extract_csrf(setup_resp.text)
    demo_resp = client.post(
        "/demo/load",
        data={"csrf_token": dash_csrf},
        follow_redirects=True,
    )
    assert demo_resp.status_code == 200
    assert "Plan Overview" in demo_resp.text
    assert "Est. Fed + CO Taxes" in demo_resp.text
    assert "style=" not in demo_resp.text

    # Unified Real Estate Hub displays the demo Denver home
    re_hub = client.get("/real-estate")
    assert re_hub.status_code == 200
    assert "Primary Home (Denver)" in re_hub.text
    assert "style=" not in re_hub.text

    # Simulations page renders CSP-safe SVG Monte Carlo fan chart
    sim_page = client.get("/simulations")
    assert sim_page.status_code == 200
    assert 'class="mc-chart-svg"' in sim_page.text
    assert "style=" not in sim_page.text

    # /aca-roth auto-expands Year 1 reconciliation drawer
    aca_page = client.get("/aca-roth")
    assert aca_page.status_code == 200
    assert "detail-row is-open" in aca_page.text


def test_accounts_us_equity_default_income_streams_and_portfolio_aggregation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path = _make_first_run_client(monkeypatch, tmp_path)
    csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login/setup",
        data={
            "csrf_token": csrf,
            "passphrase": "my-secure-passphrase-2026",
            "confirm_passphrase": "my-secure-passphrase-2026",
        },
        follow_redirects=True,
    )

    # Accounts page defaults new accounts to 100% US Equity
    accts_page = client.get("/setup/accounts")
    assert accts_page.status_code == 200
    assert 'name="w_us_equity_pct" value="100"' in accts_page.text
    assert 'name="w_cash_pct" value="0"' in accts_page.text

    # Seed multi-state profile (TX) + income stream via UI
    prof_page = client.get("/setup/profile")
    assert "TX — Texas" in prof_page.text
    p_csrf = _extract_csrf(prof_page.text)
    r = client.post(
        "/setup/profile/household",
        data={
            "csrf_token": p_csrf,
            "filing_status": "single",
            "state": "TX",
            "household_size": "1",
            "m1_id": "primary",
            "m1_birth_date": "1985-04-10",
            "m1_retirement_date": "2035-06-01",
            "m1_life_expectancy": "95",
            "m1_ss_eligible": "true",
            "m1_ss_claiming_age": "70",
            "m1_ss_pia": "3000",
        },
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "Texas (TX)" in r.text

    inc_resp = client.post(
        "/setup/profile/income/save",
        data={
            "csrf_token": _extract_csrf(r.text),
            "income_name": "Engineering Salary",
            "stream_type": "w2_salary",
            "owner_id": "primary",
            "annual_amount_usd": "180000",
            "pretax_401k_usd": "23500",
            "end_at_retirement": "true",
        },
        follow_redirects=True,
    )
    assert inc_resp.status_code == 200
    assert "Engineering Salary" in inc_resp.text

    # Seed Taxable + Roth accounts both holding VTI, then verify /portfolio aggregates VTI
    store = CentsibilityStore(db_path)
    store.upsert_account(
        UiAccount(
            id="acct_taxable",
            name="Vanguard Taxable",
            owner_id="primary",
            tax_bucket=TaxBucket.TAXABLE_BROKERAGE,
            balance_usd=Decimal("100000.00"),
            asset_class_weights={"us_equity": Decimal("1.00")},
        )
    )
    store.upsert_account(
        UiAccount(
            id="acct_roth",
            name="Fidelity Roth IRA",
            owner_id="primary",
            tax_bucket=TaxBucket.ROTH_IRA,
            balance_usd=Decimal("50000.00"),
            asset_class_weights={"us_equity": Decimal("1.00")},
        )
    )
    store.upsert_lot(
        UiTaxLot(
            id="lot_vti_1",
            account_id="acct_taxable",
            symbol="VTI",
            acquired_date=date(2021, 1, 15),
            quantity=Decimal("400"),
            cost_basis_usd=Decimal("70000.00"),
            current_price_usd=Decimal("250.00"),
            current_value_usd=Decimal("100000.00"),
        )
    )
    store.upsert_position(
        UiPosition(
            id="pos_vti_roth",
            account_id="acct_roth",
            symbol="VTI",
            quantity=Decimal("200"),
            current_price_usd=Decimal("250.00"),
            current_value_usd=Decimal("50000.00"),
        )
    )

    port = client.get("/portfolio")
    assert port.status_code == 200
    assert "VTI" in port.text
    assert "$150,000.00" in port.text  # 100k taxable + 50k Roth combined
    assert "Vanguard Taxable" in port.text
    assert "Fidelity Roth IRA" in port.text

    # Filter by Tax-Free shows only the $50k Roth portion
    port_tf = client.get("/portfolio?tax_type=tax_free")
    assert port_tf.status_code == 200
    assert "1 ticker · $50,000.00" in port_tf.text

    # Detail view renders cleanly
    port_det = client.get("/portfolio?view=detail")
    assert port_det.status_code == 200
    assert "Flat Account Detail" in port_det.text


def test_spending_analyzer_to_setup_spending_bridge(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path = _make_first_run_client(monkeypatch, tmp_path)
    csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login/setup",
        data={
            "csrf_token": csrf,
            "passphrase": "my-secure-passphrase-2026",
            "confirm_passphrase": "my-secure-passphrase-2026",
        },
        follow_redirects=True,
    )

    # Seed categorized 2025 Spending Analyzer transactions (Fixed Groceries, Dining, Mortgage)
    store = CentsibilityStore(db_path)
    store.insert_bank_transactions(
        [
            BankTransaction(
                id="tx1",
                import_fingerprint="h1",
                tx_date=date(2025, 1, 15),
                tax_year=2025,
                source_bank="chase",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                description="TRADER JOES",
                withdrawals_usd=Decimal("12000.00"),
                expense_type="Groceries",
                eligible_expense=SpendBucket.FIXED,
            ),
            BankTransaction(
                id="tx2",
                import_fingerprint="h2",
                tx_date=date(2025, 12, 15),
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                description="DINING OUT",
                withdrawals_usd=Decimal("6000.00"),
                expense_type="Dining",
                eligible_expense=SpendBucket.DISCRETIONARY,
            ),
            BankTransaction(
                id="tx3",
                import_fingerprint="h3",
                tx_date=date(2025, 6, 1),
                tax_year=2025,
                source_bank="chase",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                description="MORTGAGE CO",
                withdrawals_usd=Decimal("24000.00"),
                expense_type="Mortgage",
                eligible_expense=SpendBucket.FIXED,
            ),
        ]
    )

    sp_page = client.get("/setup/spending")
    assert sp_page.status_code == 200
    assert "Pre-Fill from Spending Analyzer (2025 Actuals)" in sp_page.text

    # Seed estimator excluding housing -> $1,000/mo Essential, $500/mo Discretionary
    seed_resp = client.post(
        "/setup/spending/seed-from-tracker",
        data={
            "csrf_token": _extract_csrf(sp_page.text),
            "seed_year": "2025",
            "exclude_housing": "true",
        },
        follow_redirects=True,
    )
    assert seed_resp.status_code == 200
    assert "Seeded Monthly Estimator from 2025 Spending Analyzer actuals" in seed_resp.text
    saved = store.get_spending()
    assert saved is not None
    assert saved.monthly_essential_usd == Decimal("1000.00")
    assert saved.monthly_discretionary_usd == Decimal("500.00")


def test_spending_dashboard_collapsible_sidebar_and_page_upgrades(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path = _make_first_run_client(monkeypatch, tmp_path)
    csrf = _extract_csrf(client.get("/login").text)
    client.post(
        "/login/setup",
        data={
            "csrf_token": csrf,
            "passphrase": "my-secure-passphrase-2026",
            "confirm_passphrase": "my-secure-passphrase-2026",
        },
        follow_redirects=True,
    )

    # Empty state on /expenses + collapsible sidebar controls present
    empty_dash = client.get("/expenses")
    assert empty_dash.status_code == 200
    assert "Start Tracking Your Actual Spending" in empty_dash.text
    assert 'id="sidebar-collapse-btn"' in empty_dash.text
    assert 'id="sidebar-expand-btn"' in empty_dash.text

    # Seed multi-year transactions (2024 + 2025)
    store = CentsibilityStore(db_path)
    store.insert_bank_transactions(
        [
            BankTransaction(
                id="s24_1",
                import_fingerprint="s24_1",
                tx_date=date(2024, 3, 10),
                tax_year=2024,
                source_bank="chase",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                description="WHOLE FOODS MARKET",
                withdrawals_usd=Decimal("8400.00"),
                expense_type="Groceries",
                eligible_expense=SpendBucket.FIXED,
            ),
            BankTransaction(
                id="s25_1",
                import_fingerprint="s25_1",
                tx_date=date(2025, 2, 14),
                tax_year=2025,
                source_bank="chase",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                description="WHOLE FOODS MARKET",
                withdrawals_usd=Decimal("10800.00"),
                expense_type="Groceries",
                eligible_expense=SpendBucket.FIXED,
            ),
            BankTransaction(
                id="s25_2",
                import_fingerprint="s25_2",
                tx_date=date(2025, 7, 4),
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                description="BISTRO DINING",
                withdrawals_usd=Decimal("4200.00"),
                expense_type="Dining",
                eligible_expense=SpendBucket.DISCRETIONARY,
            ),
        ]
    )

    # Spending Dashboard renders monthly SVG chart, top categories, merchants, YoY (CSP-safe)
    sp_dash = client.get("/expenses?year=2025")
    assert sp_dash.status_code == 200
    assert "Monthly Spending Trend (2025)" in sp_dash.text
    assert 'class="spend-chart-svg"' in sp_dash.text
    assert "Top Category Groups (2025)" in sp_dash.text
    assert "WHOLE FOODS MARKET" in sp_dash.text
    assert "Multi-Year Trend" in sp_dash.text
    assert "style=" not in sp_dash.text

    # Import page shows Statement Coverage Matrix
    imp_page = client.get("/expenses/import")
    assert imp_page.status_code == 200
    assert "Statement Coverage" in imp_page.text

    # Transactions page shows Quick Filter Chips
    tx_page = client.get("/expenses/transactions?year=2025")
    assert tx_page.status_code == 200
    assert 'class="quick-chips"' in tx_page.text

    # Annual Summary shows Month-by-Month Totals with MoM % & drill-down, and no Flat Detail
    sum_page = client.get("/expenses/summary?year=2025")
    assert sum_page.status_code == 200
    assert "Monthly Trends (2025)" in sum_page.text
    assert "All Categories — Flat Detail" not in sum_page.text

    # YoY page shows SVG bar chart & Biggest Category Movers, and no Flat Detail
    yoy_page = client.get("/expenses/yoy")
    assert yoy_page.status_code == 200
    assert 'class="spend-chart-svg"' in yoy_page.text
    assert "Biggest Category Movers" in yoy_page.text
    assert "All Categories — Flat Detail" not in yoy_page.text
    assert "style=" not in yoy_page.text

    # Categories page has instant category filter input
    cat_page = client.get("/expenses/categories")
    assert cat_page.status_code == 200
    assert 'data-cat-filter="category-tree-table"' in cat_page.text

