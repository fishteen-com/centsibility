"""Tests for 1871+ Shiller backtest, 10,000-path vectorized Monte Carlo, and .xlsx/.csv export."""

from __future__ import annotations

import csv
import io
import time
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

from centsibility.config import GuardrailsConfig, load_config
from centsibility.export.workbook import (
    export_audit_ledger_csv,
    export_audit_workbook_xlsx,
    export_ledger_csv_bytes,
)
from centsibility.simulation.deterministic import (
    compare_mortgage_payoff_scenarios,
    run_deterministic_simulation,
)
from centsibility.simulation.monte_carlo import (
    compare_home_sale_mc_scenarios,
    run_monte_carlo,
    run_monte_carlo_from_config,
)
from centsibility.simulation.shiller_backtest import (
    apply_guyton_klinger_guardrail,
    load_shiller_series,
    run_shiller_backtest,
)


def _example_cfg():
    return load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")


def _synthetic_balances() -> dict[str, Decimal]:
    return {
        "treasury_buffer": Decimal("320000.00"),
        "taxable_fidelity": Decimal("450000.00"),
        "taxable_vanguard": Decimal("380000.00"),
        "taxable_schwab": Decimal("250000.00"),
        "trad_401k_primary": Decimal("920000.00"),
        "trad_ira_spouse": Decimal("480000.00"),
        "roth_ira_primary": Decimal("310000.00"),
        "hsa_primary": Decimal("85000.00"),
    }


def test_guyton_klinger_respects_essential_floor() -> None:
    gk = GuardrailsConfig(
        initial_withdrawal_rate=Decimal("0.040"),
        upper_guardrail_factor=Decimal("1.20"),  # triggers above 4.8% WR
        lower_guardrail_factor=Decimal("0.80"),
        adjustment_pct=Decimal("0.10"),
        respect_essential_floor=True,
    )
    # Portfolio dropped to $1.0M while prior withdrawal was $52k -> WR > 4.8% triggers 10% cut
    # ($52k * 0.90 = $46.8k), BUT essential floor is $50,000 -> MUST clamp to $50,000!
    decision = apply_guyton_klinger_guardrail(
        current_portfolio_usd=Decimal("1000000.00"),
        prior_withdrawal_usd=Decimal("52000.00"),
        essential_floor_usd=Decimal("50000.00"),
        cpi_annual=Decimal("0.03"),
        prior_portfolio_return=Decimal("-0.15"),
        guardrails=gk,
    )
    assert decision.action == "capital_preservation_cut"
    assert decision.floor_binding is True
    assert decision.withdrawal_usd == Decimal("50000.00")


@pytest.mark.simulation
def test_shiller_1871_rolling_backtest_and_guardrail_benefit() -> None:
    series = load_shiller_series()
    assert series[0].year == 1871
    assert series[-1].year == 2025
    assert len(series) == 155

    # 30-year rolling cohorts across 1871..2025 => 126 historical cohorts
    with_gk = run_shiller_backtest(
        initial_portfolio_usd=Decimal("2500000.00"),
        initial_annual_spending_usd=Decimal("115000.00"),
        essential_floor_usd=Decimal("70000.00"),
        horizon_years=30,
        equity_weight=Decimal("0.70"),
        annual_ss_real_usd=Decimal("45000.00"),
        ss_start_year_index=15,
        enable_guardrails=True,
    )
    without_gk = run_shiller_backtest(
        initial_portfolio_usd=Decimal("2500000.00"),
        initial_annual_spending_usd=Decimal("115000.00"),
        essential_floor_usd=Decimal("70000.00"),
        horizon_years=30,
        equity_weight=Decimal("0.70"),
        annual_ss_real_usd=Decimal("45000.00"),
        ss_start_year_index=15,
        enable_guardrails=False,
    )

    assert with_gk.cohort_count == 126
    assert with_gk.success_rate >= without_gk.success_rate
    assert with_gk.avg_guardrail_cuts > Decimal("0.00")
    # Every surviving cohort must strictly respect the $70k real essential floor
    for coh in with_gk.cohorts:
        if coh.survived:
            assert coh.min_real_withdrawal_usd >= Decimal("69999.00")


@pytest.mark.simulation
def test_monte_carlo_10000_paths_speed_reproducibility_and_fx_vol() -> None:
    cfg = _example_cfg()
    t0 = time.perf_counter()
    mc_fx_on = run_monte_carlo_from_config(
        cfg,
        initial_portfolio_usd=Decimal("3195000.00"),
        initial_annual_spending_usd=Decimal("120000.00"),
        essential_floor_usd=Decimal("80000.00"),
        horizon_years=40,
        enable_fx_volatility_override=True,
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 3.0, f"10,000-path Monte Carlo took {elapsed:.2f}s (expected < 3.0s)"
    assert mc_fx_on.paths == 10_000
    assert len(mc_fx_on.yearly_percentiles) == 40
    assert mc_fx_on.p10_ending_real_usd <= mc_fx_on.p50_ending_real_usd
    assert mc_fx_on.p50_ending_real_usd <= mc_fx_on.p90_ending_real_usd
    assert mc_fx_on.foreign_rental_usd_cf_std_dev > Decimal("0.00")

    # Reproducibility check: identical seed => bit-for-bit identical results
    mc_repeat = run_monte_carlo_from_config(
        cfg,
        initial_portfolio_usd=Decimal("3195000.00"),
        initial_annual_spending_usd=Decimal("120000.00"),
        essential_floor_usd=Decimal("80000.00"),
        horizon_years=40,
        enable_fx_volatility_override=True,
    )
    assert mc_repeat == mc_fx_on

    # FX volatility disabled => $0.00 std dev in foreign rental USD cash flow
    mc_fx_off = run_monte_carlo_from_config(
        cfg,
        initial_portfolio_usd=Decimal("3195000.00"),
        initial_annual_spending_usd=Decimal("120000.00"),
        essential_floor_usd=Decimal("80000.00"),
        horizon_years=40,
        enable_fx_volatility_override=False,
    )
    assert mc_fx_off.foreign_rental_usd_cf_std_dev == Decimal("0.00")

    # Zero-volatility boundary test: all percentiles collapse to identical deterministic path
    zero_vol = run_monte_carlo(
        initial_portfolio_usd=Decimal("2000000.00"),
        initial_annual_spending_usd=Decimal("70000.00"),
        essential_floor_usd=Decimal("50000.00"),
        horizon_years=20,
        paths=200,
        seed=1,
        volatilities={
            "us_equity": Decimal("0"),
            "intl_equity": Decimal("0"),
            "bonds": Decimal("0"),
            "cpi": Decimal("0"),
        },
        enable_fx_volatility=False,
        enable_guardrails=False,
    )
    assert zero_vol.p10_ending_real_usd == zero_vol.p50_ending_real_usd
    assert zero_vol.p50_ending_real_usd == zero_vol.p90_ending_real_usd


@pytest.mark.export
def test_excel_and_csv_export_sheets_and_cent_parity(tmp_path: Path) -> None:
    cfg = _example_cfg()
    det = run_deterministic_simulation(
        cfg,
        initial_balances=_synthetic_balances(),
        pre_retirement_earned_income_usd=Decimal("240000.00"),
        end_year_override=2045,
    )
    shiller = run_shiller_backtest(
        initial_portfolio_usd=Decimal("3000000.00"),
        initial_annual_spending_usd=Decimal("110000.00"),
        essential_floor_usd=Decimal("75000.00"),
        horizon_years=30,
    )
    mc = run_monte_carlo(
        initial_portfolio_usd=Decimal("3000000.00"),
        initial_annual_spending_usd=Decimal("110000.00"),
        essential_floor_usd=Decimal("75000.00"),
        horizon_years=20,
        paths=500,
        seed=42,
    )
    mort_comp = compare_mortgage_payoff_scenarios(
        cfg,
        initial_balances=_synthetic_balances(),
        pre_retirement_earned_income_usd=Decimal("240000.00"),
        candidate_payoff_years=[2034],
    )

    xlsx_path = export_audit_workbook_xlsx(
        det,
        tmp_path / "retirement_audit.xlsx",
        shiller=shiller,
        monte_carlo=mc,
        mortgage_comparison=mort_comp,
    )
    csv_path = export_audit_ledger_csv(det, tmp_path / "retirement_ledger.csv")

    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    expected_sheets = [
        "Summary",
        "Annual Audit Ledger",
        "Fed vs CA Tax",
        "Foreign Rental & Sec 988",
        "Roth Ladder",
        "ACA & IRMAA",
        "Backtest & MC",
    ]
    assert wb.sheetnames == expected_sheets

    # Verify zero Excel formula errors across all sheets
    for name in expected_sheets:
        ws = wb[name]
        for row in ws.iter_rows(values_only=True):
            for cell in row:
                if isinstance(cell, str):
                    assert not cell.startswith(("#REF!", "#VALUE!", "#DIV/0!", "#NAME?"))

    # Verify cent-for-cent parity between .xlsx Annual Audit Ledger and .csv export
    ws_led = wb["Annual Audit Ledger"]
    csv_rows = list(csv.reader(io.StringIO(export_ledger_csv_bytes(det).decode("utf-8"))))
    assert csv_path.read_bytes() == export_ledger_csv_bytes(det)
    assert len(csv_rows) == len(det.rows) + 1
    assert ws_led.max_row == len(det.rows) + 1

    # Compare final year's Ending Net Worth between XLSX, CSV, and DeterministicResult
    xlsx_last_nw = Decimal(str(ws_led.cell(row=ws_led.max_row, column=26).value)).quantize(
        Decimal("0.01")
    )
    csv_last_nw = Decimal(csv_rows[-1][25])
    assert xlsx_last_nw == csv_last_nw == det.ending_net_worth_usd


@pytest.mark.simulation
def test_mc_and_shiller_do_not_inflate_nominal_housing_and_track_home_sale() -> None:
    # Zero-volatility MC with 100% nominal housing ($50k/yr fixed, $0 non-housing) and 8% CPI:
    # If housing were wrongly inflated by CPI or double-counted in the floor, portfolio would drain
    # far faster than $50k/yr nominal.
    fixed_housing = tuple(Decimal("50000.00") for _ in range(10))
    mc_housing = run_monte_carlo(
        initial_portfolio_usd=Decimal("1000000.00"),
        initial_annual_spending_usd=Decimal("50000.00"),
        essential_floor_usd=Decimal("0.00"),
        horizon_years=10,
        paths=100,
        seed=7,
        cpi_mean=Decimal("0.08"),
        expected_returns={
            "us_equity": Decimal("0"),
            "intl_equity": Decimal("0"),
            "bonds": Decimal("0"),
            "cash_treasury": Decimal("0"),
        },
        volatilities={
            "us_equity": Decimal("0"),
            "intl_equity": Decimal("0"),
            "bonds": Decimal("0"),
            "cpi": Decimal("0"),
        },
        housing_schedule_nominal=fixed_housing,
        effective_tax_rate=Decimal("0"),
        enable_fx_volatility=False,
        enable_guardrails=False,
    )
    # 10 years * $50,000 flat nominal = $500,000 drawn -> $500,000 nominal remaining;
    # deflated by 1.08^10 = 2.158925 -> ~$231,597 real (would be <$100k if inflated by 8% CPI!).
    assert mc_housing.p50_ending_real_usd >= Decimal("230500.00")
    assert mc_housing.p50_ending_real_usd <= Decimal("232500.00")

    # Shiller backtest with flat nominal housing schedule must not inflate or double-count housing
    shiller = run_shiller_backtest(
        initial_portfolio_usd=Decimal("2000000.00"),
        initial_annual_spending_usd=Decimal("90000.00"),
        essential_floor_usd=Decimal("30000.00"),
        horizon_years=30,
        housing_schedule_nominal=tuple(
            Decimal("40000.00") if y < 10 else Decimal("10000.00") for y in range(30)
        ),
    )
    assert shiller.success_rate > Decimal("0.90")

    # Monte Carlo home equity tracking + Keep vs. Sell Home comparison
    cfg = _example_cfg()
    det = run_deterministic_simulation(cfg, initial_balances=_synthetic_balances())
    h_sched = tuple(r.primary_housing_outflow_usd for r in det.rows[:30])
    d_sched = tuple(r.primary_mortgage_balance_usd for r in det.rows[:30])

    comp = compare_home_sale_mc_scenarios(
        cfg,
        initial_portfolio_usd=Decimal("2000000.00"),
        initial_annual_spending_usd=det.rows[0].total_spending_usd,
        essential_floor_usd=det.rows[0].essential_non_housing_usd,
        horizon_years=30,
        housing_schedule_nominal=h_sched,
        mortgage_balance_schedule=d_sched,
        candidate_sell_years=[2028, 2033],
        post_sale_monthly_housing_usd=Decimal("3500.00"),
        paths_per_scenario=300,
    )
    assert len(comp) == 3  # Keep + Sell 2028 + Sell 2033
    keep_sc, sell_2028, sell_2033 = comp
    assert keep_sc.sell_home_year is None
    assert keep_sc.p50_ending_real_home_equity_usd > Decimal("0.00")
    assert keep_sc.p50_ending_real_net_worth_usd > keep_sc.p50_ending_real_portfolio_usd
    assert sell_2028.sell_home_year == 2028
    assert sell_2028.est_sale_net_proceeds_usd > Decimal("400000.00")
    assert sell_2028.p50_ending_real_home_equity_usd == Decimal("0.00")
    assert sell_2028.p50_ending_real_net_worth_usd == sell_2028.p50_ending_real_portfolio_usd
    assert sell_2033.sell_home_year == 2033
    assert sell_2033.est_sale_net_proceeds_usd > sell_2028.est_sale_net_proceeds_usd
