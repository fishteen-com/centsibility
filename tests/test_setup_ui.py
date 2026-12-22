"""End-to-end tests for Phase 7B–7E UI-managed Setup Modules 1–4 and JSON Backup/Restore."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from centsibility.ingestion.prices import Quote
from centsibility.storage.db import CentsibilityStore
from tests._helpers import make_authenticated_client


class _StubPriceProvider:
    _YIELDS = {
        "VTI": Decimal("0.0150"),
        "VXUS": Decimal("0.0300"),
    }

    def fetch(self, symbols: list[str]) -> dict[str, Quote]:
        now = datetime.now(UTC)
        return {
            s: Quote(
                symbol=s,
                price=Decimal("300.00"),
                as_of=now,
                trailing_dividend_yield=self._YIELDS.get(s.upper()),
            )
            for s in symbols
        }


def _make_blank_app_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[TestClient, Path, str]:
    return make_authenticated_client(
        monkeypatch,
        tmp_path,
        passphrase="ui-setup-test-passphrase-2026",
        session_secret="b" * 64,
        csrf_path="/setup/profile",
        price_provider=_StubPriceProvider(),
    )


def test_full_ui_setup_flow_from_blank_db_to_live_simulations_and_backup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path, csrf = _make_blank_app_client(monkeypatch, tmp_path)

    # Starts completely empty with zero placeholder balances
    dash_empty = client.get("/")
    assert dash_empty.status_code == 200
    assert "Setup Required" in dash_empty.text
    assert "$220,000" not in dash_empty.text

    # CSRF protection enforced on setup POST endpoints
    no_csrf = client.post(
        "/setup/profile/household",
        data={"filing_status": "single"},
        follow_redirects=False,
    )
    assert no_csrf.status_code == 403

    # --- Module 1: Profile (Household, CA Home, Foreign Rental, ACA, Assumptions) ---
    r = client.post(
        "/setup/profile/household",
        data={
            "csrf_token": csrf,
            "filing_status": "mfj",
            "state": "CA",
            "ca_rating_area": "7",
            "household_size": "2",
            "m1_id": "primary",
            "m1_birth_date": "1982-05-15",
            "m1_retirement_date": "2034-06-01",
            "m1_life_expectancy": "95",
            "m1_ss_eligible": "true",
            "m1_ss_claiming_age": "70",
            "m1_ss_pia": "3200",
            "m1_form_8606_basis": "0",
            "m2_id": "spouse",
            "m2_birth_date": "1984-09-20",
            "m2_retirement_date": "2034-06-01",
            "m2_life_expectancy": "95",
            "m2_ss_eligible": "true",
            "m2_ss_claiming_age": "67",
            "m2_ss_pia": "2400",
            "m2_form_8606_basis": "0",
        },
        follow_redirects=True,
    )
    assert r.status_code == 200
    assert "Saved Household" in r.text

    r = client.post(
        "/setup/real-estate/home",
        data={
            "csrf_token": csrf,
            "home_enabled": "true",
            "purchase_date": "2020-07-01",
            "purchase_price_usd": "1100000",
            "current_market_value_usd": "1350000",
            "original_principal_usd": "880000",
            "current_balance_usd": "745000",
            "interest_rate_pct": "3.125",
            "monthly_pi_usd": "3769.70",
            "origination_date": "2020-07-01",
            "payoff_date": "2050-07-01",
            "assessed_value_usd": "1190650",
            "base_tax_rate_pct": "1.1",
            "prop13_cap_pct": "2",
            "parcel_assessments_usd": "1450",
            "annual_insurance_usd": "3600",
            "annual_maintenance_usd": "9500",
            "ins_maint_spread_pct": "1.5",
            "candidate_payoff_dates": "2034-01-01, 2034-07-01",
        },
        follow_redirects=True,
    )
    assert "Saved California Primary Residence" in r.text

    # Verify HELOC on Primary Residence saves & is preserved across home updates
    heloc_resp = client.post(
        "/setup/real-estate/heloc",
        data={
            "csrf_token": csrf,
            "heloc_enabled": "true",
            "heloc_credit_limit_usd": "200000",
            "heloc_balance_usd": "45000",
            "heloc_rate_pct": "7.5",
            "heloc_monthly_payment_usd": "900",
            "heloc_io_until": "2028-12-31",
            "heloc_payoff_date": "2035-12-31",
            "heloc_home_improvement": "true",
        },
        follow_redirects=True,
    )
    assert "Saved HELOC on Primary Residence" in heloc_resp.text

    # Verify percentage 3.125 converted to exact Decimal 0.03125 and HELOC persisted in SQLite
    store = CentsibilityStore(db_path)
    prof = store.get_profile()
    assert prof is not None and prof.primary_residence_ca is not None
    assert prof.primary_residence_ca.mortgage.interest_rate_annual == Decimal("0.03125")
    assert prof.primary_residence_ca.heloc is not None
    assert prof.primary_residence_ca.heloc.current_balance_usd == Decimal("45000.00")
    assert prof.primary_residence_ca.heloc.interest_rate_annual == Decimal("0.075")

    r = client.post(
        "/setup/real-estate/rentals/save",
        data={
            "csrf_token": csrf,
            "rental_name": "Lisbon Flat",
            "country_code": "PT",
            "native_currency": "EUR",
            "placed_in_service_date": "2021-03-01",
            "dep_years_fed": "30",
            "dep_years_ca": "40",
            "purchase_price_native": "350000",
            "land_value_pct": "25",
            "closing_costs_native": "18000",
            "acquisition_fx": "1.19",
            "mort_origination_date": "2021-03-01",
            "mort_origination_fx": "1.19",
            "mort_original_principal": "245000",
            "mort_current_balance": "212000",
            "mort_interest_rate_pct": "3.2",
            "mort_monthly_pi": "1185",
            "mort_payoff_date": "2046-03-01",
            "monthly_gross_rent_native": "1850",
            "vacancy_rate_pct": "5",
            "annual_opex_native": "3800",
            "rent_inflation_pct": "2.5",
            "opex_inflation_pct": "3.0",
            "foreign_tax_rate_pct": "25",
            "fx_spot": "1.08",
            "fx_drift_pct": "0",
            "fx_vol_pct": "8",
        },
        follow_redirects=True,
    )
    assert "Saved foreign rental property" in r.text

    r = client.post(
        "/setup/profile/aca",
        data={
            "csrf_token": csrf,
            "aca_enabled": "true",
            "csr_enabled": "true",
            "benchmark_silver_age40": "560",
            "medical_spread_pct": "2.0",
            "target_fpl_ceiling_pct": "390",
            "oop_csr_94": "1200",
            "oop_csr_87": "2800",
            "oop_csr_73": "5400",
            "oop_silver_standard": "8200",
        },
        follow_redirects=True,
    )
    assert "Saved Covered California" in r.text

    r = client.post(
        "/setup/profile/assumptions",
        data={
            "csrf_token": csrf,
            "start_year": "2027",
            "cpi_annual_pct": "2.5",
            "ret_us_equity_pct": "7.5",
            "ret_intl_equity_pct": "7.0",
            "ret_bonds_pct": "4.2",
            "ret_cash_pct": "3.5",
            "mc_paths": "500",
            "mc_seed": "42",
            "mc_enable_fx_volatility": "true",
            "vol_us_equity_pct": "16",
            "vol_intl_equity_pct": "18",
            "vol_bonds_pct": "6",
            "vol_cpi_pct": "1.5",
            "initial_wr_pct": "4.0",
            "upper_guardrail_pct": "120",
            "lower_guardrail_pct": "80",
            "guardrail_adj_pct": "10",
            "respect_essential_floor": "true",
            "enable_roth_conversion_ladder": "true",
            "roth_ladder_target_years_ahead": "5",
            "roth_ladder_max_fed_pct": "12",
            "sepp_method": "fixed_amortization",
        },
        follow_redirects=True,
    )
    assert "Saved Retirement Strategy" in r.text

    # --- Module 2: Accounts & Balances + Roth Conversion Cohort ---
    # Invalid weights summing to 90% => friendly inline error, no 500
    bad_acct = client.post(
        "/setup/accounts/save",
        data={
            "csrf_token": csrf,
            "name": "Bad Weights",
            "owner_id": "primary",
            "tax_bucket": "cash_treasury",
            "balance_usd": "10000",
            "w_cash_pct": "90",
        },
        follow_redirects=True,
    )
    assert bad_acct.status_code == 200
    assert "Account error:" in bad_acct.text

    for acct_data in (
        {
            "name": "Treasury Buffer",
            "owner_id": "primary",
            "tax_bucket": "cash_treasury",
            "balance_usd": "200000",
            "ca_treasury_exempt_pct": "98",
            "w_cash_pct": "100",
        },
        {
            "name": "Joint Brokerage",
            "owner_id": "primary",
            "tax_bucket": "taxable_brokerage",
            "balance_usd": "600000",
            "dividend_yield_pct": "1.8",
            "qualified_dividend_ratio_pct": "85",
            "w_us_equity_pct": "75",
            "w_intl_equity_pct": "25",
        },
        {
            "name": "Primary 401k",
            "owner_id": "primary",
            "tax_bucket": "traditional_401k",
            "balance_usd": "900000",
            "rule_of_55_eligible": "true",
            "w_us_equity_pct": "70",
            "w_bonds_pct": "30",
        },
        {
            "name": "Primary Roth IRA",
            "owner_id": "primary",
            "tax_bucket": "roth_ira",
            "balance_usd": "250000",
            "original_contributions_usd": "70000",
            "w_us_equity_pct": "100",
        },
    ):
        resp = client.post(
            "/setup/accounts/save",
            data={"csrf_token": csrf, **acct_data},
            follow_redirects=True,
        )
        assert "Saved account" in resp.text

    cohort_resp = client.post(
        "/setup/accounts/primary_roth_ira/cohorts/add",
        data={
            "csrf_token": csrf,
            "tax_year": "2024",
            "taxable_converted_usd": "35000",
            "nontaxable_converted_usd": "0",
        },
        follow_redirects=True,
    )
    assert "Added 2024 Roth conversion cohort" in cohort_resp.text

    # --- Module 3: Taxable Lots (Manual + CSV Upload Diff + Fidelity Paste + Live Prices) ---
    lot_resp = client.post(
        "/setup/lots/save",
        data={
            "csrf_token": csrf,
            "account_id": "joint_brokerage",
            "symbol": "VTI",
            "acquired_date": "2019-03-15",
            "quantity": "1000",
            "cost_basis_usd": "150000",
            "current_price_usd": "280",
        },
        follow_redirects=True,
    )
    assert "Saved lot for VTI" in lot_resp.text
    assert store.list_lots()[0].current_value_usd == Decimal("280000.00")

    # CSV upload diff preview + commit
    csv_body = (
        "Symbol,Description,Acquired,Quantity,"
        "Cost Basis Total,Average Cost Basis,Current Value,Term\n"
        "VTI,VANGUARD TOTAL,Mar-15-2019,1000,$150000.00,$150.00,$280000.00,Long-term\n"
        "VXUS,VANGUARD INTL,Jun-10-2023,2000,$110000.00,$55.00,$124000.00,Long-term\n"
    )
    preview = client.post(
        "/setup/lots/import/preview",
        data={
            "csrf_token": csrf,
            "import_source": "csv",
            "account_id": "joint_brokerage",
            "brokerage_format": "fidelity",
        },
        files={"csv_file": ("fidelity_lots.csv", csv_body.encode("utf-8"), "text/csv")},
    )
    assert preview.status_code == 200
    assert "Import Diff Preview" in preview.text
    assert "+1 Added" in preview.text
    assert "1 Unchanged" in preview.text

    payload_match = re.search(r'name="payload_json"\s+value="([^"]+)"', preview.text)
    assert payload_match is not None
    import html as html_lib

    commit = client.post(
        "/setup/lots/import/commit",
        data={
            "csrf_token": csrf,
            "account_id": "joint_brokerage",
            "scope_symbol": "",
            "remove_missing": "false",
            "payload_json": html_lib.unescape(payload_match.group(1)),
        },
        follow_redirects=True,
    )
    assert "Merged lots: +1 added" in commit.text

    # Re-importing the exact same CSV creates ZERO duplicates
    repreview = client.post(
        "/setup/lots/import/preview",
        data={
            "csrf_token": csrf,
            "import_source": "csv",
            "account_id": "joint_brokerage",
            "brokerage_format": "fidelity",
        },
        files={"csv_file": ("fidelity_lots.csv", csv_body.encode("utf-8"), "text/csv")},
    )
    assert "+0 Added" in repreview.text
    assert "2 Unchanged" in repreview.text

    # Manual re-add with matching lot_number deduplicates in place instead of creating a 3rd lot
    lot_with_no = client.post(
        "/setup/lots/save",
        data={
            "csrf_token": csrf,
            "account_id": "joint_brokerage",
            "symbol": "QQQ",
            "lot_number": "LOT-2024-99",
            "acquired_date": "2024-01-10",
            "quantity": "10",
            "cost_basis_usd": "4000",
            "current_price_usd": "450",
        },
        follow_redirects=True,
    )
    assert "Saved lot for QQQ" in lot_with_no.text
    lot_dup = client.post(
        "/setup/lots/save",
        data={
            "csrf_token": csrf,
            "account_id": "joint_brokerage",
            "symbol": "QQQ",
            "lot_number": "LOT-2024-99",
            "acquired_date": "2024-01-10",
            "quantity": "10",
            "cost_basis_usd": "4000",
            "current_price_usd": "475",
        },
        follow_redirects=True,
    )
    assert "updated in place instead of creating a duplicate" in lot_dup.text
    qqq_lots = [lot for lot in store.list_lots() if lot.symbol == "QQQ"]
    assert len(qqq_lots) == 1
    assert qqq_lots[0].current_value_usd == Decimal("4750.00")

    # Clean up QQQ test lot so refresh assertions stay exact on VTI + VXUS
    store.delete_lot(qqq_lots[0].id)

    # Refresh live ticker prices & trailing dividend yields using stubbed provider ($300/share)
    refresh = client.post(
        "/setup/lots/refresh-prices",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert "Refreshed live prices for 2 tickers" in refresh.text
    assert "synced trailing dividend yields" in refresh.text
    refreshed_lots = {lot.symbol: lot for lot in store.list_lots()}
    assert refreshed_lots["VTI"].current_value_usd == Decimal("300000.00")
    assert refreshed_lots["VXUS"].current_value_usd == Decimal("600000.00")
    assert refreshed_lots["VTI"].dividend_yield == Decimal("0.0150")
    assert refreshed_lots["VXUS"].dividend_yield == Decimal("0.0300")
    # Value-weighted dividend yield for Joint Brokerage: ($300k*1.5% + $600k*3.0%) / $900k = 2.50%
    assert store.lots_dividend_yield_by_account()["joint_brokerage"] == Decimal("0.0250")
    joint_acct = store.get_account("joint_brokerage")
    assert joint_acct is not None and joint_acct.dividend_yield == Decimal("0.0250")
    lots_page = client.get("/setup/lots")
    assert "$22,500.00" in lots_page.text
    assert "2.50%" in lots_page.text

    # --- Module 3B: Retirement Holdings (/setup/positions) ---
    pos_page = client.get("/setup/positions")
    assert pos_page.status_code == 200
    assert "Retirement &amp; Non-Taxable Holdings" in pos_page.text

    # Taxable brokerage accounts must be rejected on /setup/positions
    bad_pos = client.post(
        "/setup/positions/save",
        data={
            "csrf_token": csrf,
            "account_id": "joint_brokerage",
            "symbol": "VTI",
            "quantity": "10",
            "current_price_usd": "300",
        },
        follow_redirects=True,
    )
    assert "Holding error:" in bad_pos.text

    # Import Fidelity Positions CSV into Primary 401k (filtered by account name)
    pos_csv = (
        "Account Number,Account Name,Symbol,Description,Quantity,Last Price,Current Value\n"
        "X401K,Primary 401k,FXAIX,FIDELITY 500,3000,$250.00,$750000.00\n"
        "X401K,Primary 401k,SPAXX**,FIDELITY GOVT MM,,--,$50000.00\n"
        "XROTH,Primary Roth IRA,VTI,VANGUARD TOTAL,800,$280.00,$224000.00\n"
    )
    pos_prev = client.post(
        "/setup/positions/import/preview",
        data={
            "csrf_token": csrf,
            "account_id": "primary_401k",
            "csv_account_filter": "Primary 401k",
        },
        files={"csv_file": ("Portfolio_Positions.csv", pos_csv.encode("utf-8"), "text/csv")},
    )
    assert pos_prev.status_code == 200
    assert "+2 Added" in pos_prev.text
    pos_payload_m = re.search(r'name="payload_json"\s+value="([^"]+)"', pos_prev.text)
    assert pos_payload_m is not None
    pos_commit = client.post(
        "/setup/positions/import/commit",
        data={
            "csrf_token": csrf,
            "account_id": "primary_401k",
            "remove_missing": "false",
            "payload_json": html_lib.unescape(pos_payload_m.group(1)),
        },
        follow_redirects=True,
    )
    assert "Merged holdings: +2 added" in pos_commit.text

    # Non-ticker manual retirement holding (e.g. 401k CIT) saves without ticker or shares,
    # and survives live price refresh untouched
    cit_resp = client.post(
        "/setup/positions/save",
        data={
            "csrf_token": csrf,
            "account_id": "primary_roth_ira",
            "symbol": "",
            "holding_label": "Vanguard Target 2050 CIT",
            "quantity": "",
            "current_value_usd": "75000",
        },
        follow_redirects=True,
    )
    assert "Saved holding for VANGUARD TARGET 2050 CIT" in cit_resp.text
    cit_pos = [p for p in store.list_positions(account_id="primary_roth_ira")]
    assert len(cit_pos) == 1
    assert cit_pos[0].current_value_usd == Decimal("75000.00")

    # Refresh live prices updates FXAIX to $300/sh ($900,000) while keeping SPAXX at $1/sh ($50,000)
    # and leaving the non-ticker CIT holding untouched at $75,000
    pos_ref = client.post(
        "/setup/positions/refresh-prices",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert "Refreshed live prices for 2 ticker(s)" in pos_ref.text
    assert store.positions_value_by_account()["primary_401k"] == Decimal("950000.00")
    assert store.positions_value_by_account()["primary_roth_ira"] == Decimal("75000.00")
    # Clean up extra Roth CIT holding so subsequent assertions stay on original Roth balance
    store.delete_position(cit_pos[0].id)

    # Accounts page displays "from holdings" badge cleanly without clutter
    accts_page = client.get("/setup/accounts")
    assert "from holdings" in accts_page.text
    assert "$950,000" in accts_page.text

    # Retirement positions must NEVER leak into taxable lots or withdrawal trade ticket
    assert all(lot.symbol != "FXAIX" for lot in store.list_lots())

    # --- Module 4: Quick Monthly Expense Estimator + Dated Expense ---
    est = client.post(
        "/setup/spending/estimator",
        data={
            "csrf_token": csrf,
            "monthly_essential_usd": "3500",
            "monthly_healthcare_usd": "400",
            "monthly_discretionary_usd": "1800",
            "monthly_ends_at_retirement_usd": "250",
        },
        follow_redirects=True,
    )
    assert "Saved Monthly Expense Estimate" in est.text

    dated = client.post(
        "/setup/spending/dated/add",
        data={
            "csrf_token": csrf,
            "dated_name": "Childcare",
            "dated_monthly_usd": "1200",
            "dated_end_date": "2035-06-01",
        },
        follow_redirects=True,
    )
    assert "Added temporary expense" in dated.text

    # Spending tab renders modeled monthly housing spend broken down into Primary, HELOC, & Rental
    spending_page = client.get("/setup/spending")
    assert spending_page.status_code == 200
    assert "Modeled Monthly Housing" in spending_page.text
    assert "Est. Total Monthly Spend" in spending_page.text
    assert "Primary Residence Subtotal" in spending_page.text
    assert "HELOC Subtotal" in spending_page.text
    assert "Rental: Lisbon Flat" in spending_page.text
    assert "$6,073.63" in spending_page.text  # Primary residence monthly subtotal
    assert "$900.00" in spending_page.text  # HELOC monthly payment
    assert "$6,973.63" in spending_page.text  # Modeled monthly housing spend
    assert "$14,123.63" in spending_page.text  # Combined non-housing ($7,150) + housing ($6,973.63)

    # --- Dashboard, Sidebar, Withdrawal Planner, All Views & Exports Run Live From SQLite ---
    dash = client.get("/")
    assert dash.status_code == 200
    assert "SQLite (UI-Managed)" in dash.text
    assert "Starting Portfolio" in dash.text
    assert "Monte Carlo Success (500 paths)" in dash.text
    # Left-side expanding sidebar navigation
    assert 'class="sidebar"' in dash.text
    assert "/setup/real-estate#heloc" in dash.text
    assert 'href="/withdrawals"' in dash.text

    re_page = client.get("/setup/real-estate")
    assert re_page.status_code == 200
    assert "HELOC on Primary Residence" in re_page.text

    for path in (
        "/withdrawals",
        "/ledger",
        "/mortgage",
        "/foreign-rental",
        "/aca-roth",
        "/simulations",
    ):
        page_resp = client.get(path)
        assert page_resp.status_code == 200
        # Every planning page includes interactive column tooltips & Column Guide drawer
        assert 'id="column-guide"' in page_resp.text
        assert 'class="col-help"' in page_resp.text

    # Unified Plan & Withdrawals view merges Audit Ledger, Withdrawals & ACA/Roth cleanly
    wd_default = client.get("/withdrawals")
    assert 'id="trade-ticket-drawer"' in wd_default.text
    assert 'id="trade-ticket-drawer" open' not in wd_default.text
    assert "ACA Mode" in wd_default.text
    assert "Taxable G/L" in wd_default.text
    assert "Extra Columns:" not in wd_default.text
    assert "Subtotal: Fixed Inflows" in wd_default.text
    assert "Total ACA MAGI" in wd_default.text
    assert "Total Cash Sources" in wd_default.text
    assert "Total Cash Uses" in wd_default.text

    # Audit Ledger & ACA/Roth routes render unified view with preset column groups enabled
    ledger_page = client.get("/ledger")
    assert "Home Equity" in ledger_page.text
    assert 'data-preset="ledger"' in ledger_page.text
    aca_page = client.get("/aca-roth")
    assert "Roth Limiter" in aca_page.text
    assert 'data-preset="aca_roth"' in aca_page.text

    # Simulations exposes Home Equity tracking and Sell Primary Home What-If comparison
    sim_resp = client.post(
        "/scenarios/update",
        data={
            "csrf_token": csrf,
            "next_path": "/simulations",
            "fx_volatility": "true",
            "sell_home_year": "2030",
            "post_sale_monthly_housing_usd": "4000",
            "selling_cost_pct": "6",
        },
        follow_redirects=True,
    )
    assert sim_resp.status_code == 200
    assert "What-If: Keep Primary Home vs. Selling in Different Years" in sim_resp.text
    assert "Sell Home in 2030" in sim_resp.text
    assert "P50 Home Equity (Real)" in sim_resp.text

    # Clear sell-home scenario override before continuing
    client.post(
        "/scenarios/update",
        data={
            "csrf_token": csrf,
            "next_path": "/simulations",
            "sell_home_year": "",
            "post_sale_monthly_housing_usd": "0",
        },
        follow_redirects=True,
    )

    # Build a trade ticket for $40,000 net cash and record executed sale in SQLite
    wd = client.get("/withdrawals?submitted=1&custom_raise=40000&gross_up=false")
    assert wd.status_code == 200
    assert "Actionable Trade Ticket" in wd.text
    trades_match = re.search(r'name="trades_json"\s+value="([^"]+)"', wd.text)
    net_match = re.search(r'name="net_cash_usd"\s+value="([^"]+)"', wd.text)
    assert trades_match is not None and net_match is not None

    before_cash = store.get_account("treasury_buffer")
    assert before_cash is not None
    before_lots_val = sum((lot.current_value_usd for lot in store.list_lots()), Decimal("0"))

    rec = client.post(
        "/withdrawals/record-sale",
        data={
            "csrf_token": csrf,
            "trades_json": html_lib.unescape(trades_match.group(1)),
            "net_cash_usd": html_lib.unescape(net_match.group(1)),
            "cash_account_id": "treasury_buffer",
        },
        follow_redirects=True,
    )
    assert rec.status_code == 200
    assert "Recorded sale:" in rec.text

    after_cash = store.get_account("treasury_buffer")
    assert after_cash is not None
    assert after_cash.balance_usd > before_cash.balance_usd
    after_lots_val = sum((lot.current_value_usd for lot in store.list_lots()), Decimal("0"))
    assert after_lots_val < before_lots_val

    assert client.get("/export/workbook.xlsx").status_code == 200
    assert client.get("/export/ledger.csv").status_code == 200

    # --- Backup Export & Atomic Restore into Fresh Empty DB ---
    backup = client.get("/setup/backup/export.json")
    assert backup.status_code == 200
    backup_bytes = backup.content

    fresh_db = tmp_path / "fresh" / "centsibility.db"
    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(fresh_db))
    assert "Setup Required" in client.get("/").text

    restore = client.post(
        "/setup/backup/import",
        data={"csrf_token": csrf},
        files={"backup_file": ("centsibility_backup.json", backup_bytes, "application/json")},
        follow_redirects=True,
    )
    assert "Restored plan state from JSON backup" in restore.text
    assert "SQLite (UI-Managed)" in client.get("/").text
    assert CentsibilityStore(fresh_db).positions_value_by_account()["primary_401k"] == Decimal(
        "950000.00"
    )

    # ARM Dec 2027 reset + disable housing inflation round-trip through UI into Spending tab
    arm_save = client.post(
        "/setup/real-estate/home",
        data={
            "csrf_token": csrf,
            "home_enabled": "true",
            "purchase_date": "2020-07-01",
            "purchase_price_usd": "1100000",
            "current_market_value_usd": "1350000",
            "home_appreciation_pct": "3.0",
            "original_principal_usd": "880000",
            "current_balance_usd": "745000",
            "interest_rate_pct": "3.125",
            "monthly_pi_usd": "3769.70",
            "origination_date": "2020-07-01",
            "payoff_date": "2050-07-01",
            "assessed_value_usd": "1190650",
            "base_tax_rate_pct": "1.1",
            "prop13_cap_pct": "2",
            "parcel_assessments_usd": "1450",
            "annual_insurance_usd": "3600",
            "annual_maintenance_usd": "9500",
            "ins_maint_spread_pct": "1.5",
            "disable_housing_inflation": "true",
            "is_arm": "true",
            "arm_reset_date": "2027-12-01",
            "arm_post_reset_rate_pct": "6.5",
            "arm_initial_cap_pct": "2.0",
            "arm_periodic_cap_pct": "2.0",
            "arm_lifetime_cap_pct": "5.0",
            "arm_reset_interval_months": "12",
        },
        follow_redirects=True,
    )
    assert "Saved California Primary Residence" in arm_save.text
    prof_arm = CentsibilityStore(fresh_db).get_profile()
    assert prof_arm is not None and prof_arm.primary_residence_ca is not None
    assert prof_arm.primary_residence_ca.mortgage.is_arm is True
    assert prof_arm.primary_residence_ca.insurance_and_maintenance.inflate_with_cpi is False
    assert prof_arm.primary_residence_ca.property_tax.prop13_annual_cap == Decimal("0")
    spending_arm = client.get("/setup/spending")
    assert "ARM resets 2027-12-01" in spending_arm.text
