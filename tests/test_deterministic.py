"""Multi-decade deterministic audit ledger & mortgage payoff-vs-keep comparator tests."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from centsibility.config import load_config
from centsibility.simulation.deterministic import (
    HomeSaleScenario,
    NonHousingSpendingProfile,
    compare_mortgage_payoff_scenarios,
    compute_ss_claiming_multiplier,
    run_deterministic_simulation,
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


def test_ss_claiming_multiplier_edges() -> None:
    assert compute_ss_claiming_multiplier(67) == Decimal("1")
    assert compute_ss_claiming_multiplier(70) == Decimal("1.24")
    assert compute_ss_claiming_multiplier(62) == Decimal("0.70")


@pytest.mark.simulation
def test_deterministic_45_year_accounting_identities_and_milestones() -> None:
    cfg = _example_cfg()
    spending = NonHousingSpendingProfile(
        essential_ongoing_usd=Decimal("32000.00"),
        discretionary_ongoing_usd=Decimal("18000.00"),
        ends_at_retirement_usd=Decimal("3500.00"),
        dated_expenses=(("Childcare / Tuition", Decimal("16800.00"), date(2036, 6, 1)),),
    )

    res = run_deterministic_simulation(
        cfg,
        initial_balances=_synthetic_balances(),
        spending_profile=spending,
        pre_retirement_earned_income_usd=Decimal("240000.00"),
    )

    # 2027 through 2079 (spouse born 1984 + 95 = 2079 => 53 simulated years)
    assert len(res.rows) == 53
    assert res.total_shortfall_usd == Decimal("0.00")

    # Every single simulated year must satisfy exact cash-flow conservation <= $0.01
    for row in res.rows:
        assert abs(row.solve_result.cash_flow_residual_usd) <= Decimal("0.01"), (
            f"Year {row.year} residual {row.solve_result.cash_flow_residual_usd}"
        )

    by_year = {r.year: r for r in res.rows}

    # Pre-retirement vs retired transition in 2034
    assert by_year[2033].is_retired is False
    assert by_year[2034].is_retired is True

    # Dated childcare/tuition stops after 2036
    spend_36_ex = by_year[2036].total_spending_usd - by_year[2036].primary_housing_outflow_usd
    spend_37_ex = by_year[2037].total_spending_usd - by_year[2037].primary_housing_outflow_usd
    assert spend_37_ex < spend_36_ex

    # Primary mortgage pays off cleanly in 2050 and drops to $0 balance in 2051
    assert by_year[2050].primary_mortgage_balance_usd == Decimal("0.00")
    housing_drop = (
        by_year[2049].primary_housing_outflow_usd - by_year[2051].primary_housing_outflow_usd
    )
    assert housing_drop > Decimal("40000.00")

    # ACA active pre-65 (2034..2048), Medicare only once both spouses >= 65 (2049+)
    assert by_year[2036].solve_result.aca_result.pre_65_covered_count == 2
    assert by_year[2047].solve_result.aca_result.pre_65_covered_count == 1  # Primary 65, spouse 63
    assert by_year[2049].solve_result.aca_result.pre_65_covered_count == 0

    # Primary (born 1982) starts SECURE 2.0 RMDs at age 75 (year 2057)
    assert by_year[2056].solve_result.withdrawal_traditional_mandatory_usd == Decimal("0.00")
    if by_year[2057].solve_result.ending_portfolio.traditional_total_usd > Decimal("0.00"):
        assert by_year[2057].solve_result.withdrawal_traditional_mandatory_usd > Decimal("0.00")


@pytest.mark.simulation
def test_mortgage_payoff_early_vs_keep_comparison() -> None:
    cfg = _example_cfg()
    # Start right at retirement (2034) with modest cash ($150k) and large taxable brokerage so
    # paying off the ~$745k mortgage requires liquidating taxable shares -> CG tax + ACA cliff!
    cfg_retire_now = cfg.model_copy(
        update={
            "simulation_assumptions": cfg.simulation_assumptions.model_copy(
                update={"start_year": 2034}
            )
        }
    )
    balances = _synthetic_balances()
    balances["treasury_buffer"] = Decimal("150000.00")

    comp = compare_mortgage_payoff_scenarios(
        cfg_retire_now,
        initial_balances=balances,
        candidate_payoff_years=[2034],
    )

    assert comp.keep_mortgage.payoff_year is None
    assert len(comp.early_payoff_scenarios) == 1
    early = comp.early_payoff_scenarios[0]
    assert early.payoff_year == 2034

    # Paying off a 3.125% mortgage in 2034 eliminates ~$45,236/yr of P&I starting in 2035
    assert early.post_payoff_annual_housing_savings_usd >= Decimal("45000.00")
    # Liquidating ~$600k+ of taxable shares in 2034 triggers substantial extra CG tax + ACA cliff
    assert early.payoff_year_extra_tax_and_aca_usd > Decimal("10000.00")
    # Opportunity cost of liquidating 6.5%+ equities to retire 3.125% debt lowers ending net worth
    assert early.net_worth_delta_vs_keep_usd < Decimal("0.00")
    # Both scenarios remain solvent across the full retirement horizon
    assert comp.keep_mortgage.total_shortfall_usd == Decimal("0.00")
    assert early.total_shortfall_usd == Decimal("0.00")

    # When candidate_payoff_dates is blank, smart automatic payoff years are generated
    assert cfg_retire_now.primary_residence_ca is not None
    home_blank = cfg_retire_now.primary_residence_ca.model_copy(
        update={
            "payoff_comparison": cfg_retire_now.primary_residence_ca.payoff_comparison.model_copy(
                update={"enabled": False, "candidate_payoff_dates": []}
            )
        }
    )
    cfg_blank = cfg_retire_now.model_copy(update={"primary_residence_ca": home_blank})
    auto_comp = compare_mortgage_payoff_scenarios(cfg_blank, initial_balances=balances)
    assert [s.payoff_year for s in auto_comp.early_payoff_scenarios] == [2034, 2036, 2039, 2044]


@pytest.mark.simulation
def test_deterministic_primary_home_sale_scenario_equity_and_cash_flow() -> None:
    cfg = _example_cfg()
    sale = HomeSaleScenario(
        sell_year=2030,
        selling_cost_pct=Decimal("0.06"),
        post_sale_monthly_housing_usd=Decimal("4000.00"),
    )
    res = run_deterministic_simulation(
        cfg,
        initial_balances=_synthetic_balances(),
        home_sale=sale,
        end_year_override=2035,
    )
    by_year = {r.year: r for r in res.rows}

    # Exact cash-flow conservation holds even in the home sale year
    for row in res.rows:
        assert abs(row.solve_result.cash_flow_residual_usd) <= Decimal("0.01")

    # Pre-sale year tracks positive home equity; sale year converts equity into portfolio cash
    assert by_year[2029].ending_home_equity_usd > Decimal("0.00")
    assert by_year[2030].home_sale_net_proceeds_usd > Decimal("400000.00")
    assert by_year[2030].ending_home_equity_usd == Decimal("0.00")
    assert by_year[2030].primary_mortgage_balance_usd == Decimal("0.00")
    assert (
        by_year[2030].ending_portfolio_usd
        > by_year[2029].ending_portfolio_usd + Decimal("300000")
    )
    # Post-sale housing outflow switches cleanly to replacement monthly rent ($4,000/mo inflated)
    assert by_year[2031].ending_home_equity_usd == Decimal("0.00")
    assert by_year[2031].primary_housing_outflow_usd < by_year[2029].primary_housing_outflow_usd
