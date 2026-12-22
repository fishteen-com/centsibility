"""Unit tests for MAGI-first withdrawal optimizer and cliff-aware fixed-point solver."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from centsibility.config import FilingStatus, load_config
from centsibility.domain.liquidity_gate import RothAccountState, TaxableLotState
from centsibility.domain.withdrawal_solver import (
    PortfolioState,
    YearSolveInput,
    solve_retirement_year,
)


def _example_cfg():
    return load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")


def _build_early_retiree_portfolio(
    *, cash: Decimal = Decimal("150000.00"), roth_contrib: Decimal = Decimal("60000.00")
) -> PortfolioState:
    return PortfolioState(
        cash_treasury_usd=cash,
        cash_treasury_ca_exempt_pct=Decimal("0.98"),
        taxable_lots=(
            TaxableLotState(
                "high_basis", "VTI", date(2025, 1, 10), Decimal("90000.00"), Decimal("100000.00")
            ),
            TaxableLotState(
                "low_basis", "VTI", date(2018, 3, 15), Decimal("100000.00"), Decimal("300000.00")
            ),
        ),
        traditional_401k_rule55_usd=Decimal("500000.00"),
        traditional_other_usd=Decimal("300000.00"),
        form_8606_nondeductible_basis_usd=Decimal("0.00"),
        roth_state=RothAccountState(
            total_balance=Decimal("200000.00"),
            original_contributions=roth_contrib,
        ),
        hsa_balance_usd=Decimal("50000.00"),
        hsa_unreimbursed_receipts_usd=Decimal("5000.00"),
    )


def test_magi_first_optimizer_avoids_400_fpl_cliff_and_executes_roth_ladder() -> None:
    cfg = _example_cfg()
    portfolio = _build_early_retiree_portfolio()

    # Spending = $110k (well above the $84,600 400% FPL cliff!).
    # Solver must use $0-MAGI cash/basis to fund $110k while staying strictly under 390% FPL
    # AND filling remaining headroom with a Roth ladder conversion!
    inp = YearSolveInput(
        year=2034,
        filing_status=FilingStatus.MFJ,
        household_size=2,
        member_ages=(52, 50),
        primary_age=Decimal("52"),
        primary_separation_age=Decimal("52"),
        inflation_factor=Decimal("1.00"),
        medical_inflation_factor=Decimal("1.00"),
        target_spending_usd=Decimal("110000.00"),
        cash_treasury_interest_usd=Decimal("5250.00"),
        taxable_qualified_dividends_usd=Decimal("6000.00"),
        taxable_ordinary_dividends_usd=Decimal("1000.00"),
        schedule_e_net_fed_usd=Decimal("4000.00"),
        schedule_e_net_ca_usd=Decimal("6500.00"),
        aca_config=cfg.aca_covered_ca,
        strategy=cfg.retirement_strategy,
    )

    res = solve_retirement_year(inp, portfolio)

    assert res.converged is True
    assert res.regime_used == "aca_magi_capped"
    assert res.shortfall_usd == Decimal("0.00")
    assert abs(res.cash_flow_residual_usd) <= Decimal("0.01")
    # Stayed strictly underneath the 400% FPL cliff ($84,600) despite $110k spending!
    assert res.aca_result.hit_400_fpl_cliff is False
    assert res.tax_result.aca_magi <= Decimal("84600.00")
    assert res.aca_result.premium_tax_credit_annual_usd > Decimal("10000.00")
    # Zero early withdrawal penalties
    assert res.tax_result.federal_early_penalty == Decimal("0.00")
    assert res.tax_result.ca_early_penalty == Decimal("0.00")
    # Filled remaining MAGI headroom with a voluntary Roth conversion cohort!
    assert res.roth_conversion_usd > Decimal("20000.00")
    assert any(c.tax_year == 2034 for c in res.ending_portfolio.roth_state.cohorts)


def test_solver_falls_back_cleanly_when_zero_magi_liquidity_insufficient() -> None:
    cfg = _example_cfg()
    # Tiny $0-MAGI liquidity ($5k cash, $0 Roth contrib, only low-basis taxable + Traditional)
    tight_portfolio = PortfolioState(
        cash_treasury_usd=Decimal("5000.00"),
        cash_treasury_ca_exempt_pct=Decimal("0.98"),
        taxable_lots=(
            TaxableLotState(
                "low_basis", "VTI", date(2016, 1, 10), Decimal("10000.00"), Decimal("200000.00")
            ),
        ),
        traditional_401k_rule55_usd=Decimal("400000.00"),
        traditional_other_usd=Decimal("0.00"),
        form_8606_nondeductible_basis_usd=Decimal("0.00"),
        roth_state=RothAccountState(
            total_balance=Decimal("0.00"), original_contributions=Decimal("0")
        ),
        hsa_balance_usd=Decimal("0.00"),
        hsa_unreimbursed_receipts_usd=Decimal("0.00"),
    )

    inp = YearSolveInput(
        year=2034,
        filing_status=FilingStatus.MFJ,
        household_size=2,
        member_ages=(52, 50),
        primary_age=Decimal("52"),
        primary_separation_age=Decimal("52"),
        inflation_factor=Decimal("1.00"),
        medical_inflation_factor=Decimal("1.00"),
        target_spending_usd=Decimal("140000.00"),
        aca_config=cfg.aca_covered_ca,
        strategy=cfg.retirement_strategy,
    )

    res = solve_retirement_year(inp, tight_portfolio)

    # Regime A cannot fund $140k under 400% FPL -> switches cleanly to Regime B without oscillating
    assert res.converged is True
    assert res.regime_used == "uncapped"
    assert res.shortfall_usd == Decimal("0.00")
    assert abs(res.cash_flow_residual_usd) <= Decimal("0.01")
    assert res.aca_result.hit_400_fpl_cliff is True


def test_forced_pre_59_5_traditional_draw_incurs_10_fed_plus_2_5_ca_penalty() -> None:
    cfg = _example_cfg()
    # Only Traditional IRA exists; age 52 must pay 10% Fed + 2.5% CA early withdrawal penalty
    trad_only = PortfolioState(
        cash_treasury_usd=Decimal("0.00"),
        cash_treasury_ca_exempt_pct=Decimal("0.98"),
        taxable_lots=(),
        traditional_401k_rule55_usd=Decimal("0.00"),
        traditional_other_usd=Decimal("500000.00"),
        form_8606_nondeductible_basis_usd=Decimal("0.00"),
        roth_state=RothAccountState(
            total_balance=Decimal("0.00"), original_contributions=Decimal("0")
        ),
        hsa_balance_usd=Decimal("0.00"),
        hsa_unreimbursed_receipts_usd=Decimal("0.00"),
    )

    inp = YearSolveInput(
        year=2034,
        filing_status=FilingStatus.MFJ,
        household_size=2,
        member_ages=(52, 50),
        primary_age=Decimal("52"),
        primary_separation_age=Decimal("52"),
        inflation_factor=Decimal("1.00"),
        medical_inflation_factor=Decimal("1.00"),
        target_spending_usd=Decimal("60000.00"),
        aca_config=cfg.aca_covered_ca,
        strategy=cfg.retirement_strategy,
    )

    res = solve_retirement_year(inp, trad_only)
    assert res.converged is True
    assert res.shortfall_usd == Decimal("0.00")
    assert res.withdrawal_traditional_penalized_usd > Decimal("60000.00")
    assert res.tax_result.federal_early_penalty == (
        res.withdrawal_traditional_penalized_usd * Decimal("0.10")
    ).quantize(Decimal("0.01"))
    assert res.tax_result.ca_early_penalty == (
        res.withdrawal_traditional_penalized_usd * Decimal("0.025")
    ).quantize(Decimal("0.01"))
    assert abs(res.cash_flow_residual_usd) <= Decimal("0.01")
    assert res.roth_conversion_usd == Decimal("0.00")
    assert res.roth_conversion_limiter != ""


def test_roth_conversion_executes_when_cash_drained_but_taxable_lots_available() -> None:
    cfg = _example_cfg()
    # Regression test: starting cash is $0 (or drained by Step 1), Roth contrib basis is $0,
    # yet high-basis taxable brokerage has ample liquidity to pay conversion taxes cleanly.
    zero_cash_portfolio = PortfolioState(
        cash_treasury_usd=Decimal("0.00"),
        cash_treasury_ca_exempt_pct=Decimal("0.98"),
        taxable_lots=(
            TaxableLotState(
                "high_basis", "VTI", date(2024, 1, 10), Decimal("270000.00"), Decimal("300000.00")
            ),
        ),
        traditional_401k_rule55_usd=Decimal("0.00"),
        traditional_other_usd=Decimal("500000.00"),
        form_8606_nondeductible_basis_usd=Decimal("0.00"),
        roth_state=RothAccountState(
            total_balance=Decimal("0.00"),
            original_contributions=Decimal("0.00"),
        ),
        hsa_balance_usd=Decimal("0.00"),
        hsa_unreimbursed_receipts_usd=Decimal("0.00"),
    )

    inp = YearSolveInput(
        year=2034,
        filing_status=FilingStatus.MFJ,
        household_size=2,
        member_ages=(52, 50),
        primary_age=Decimal("52"),
        primary_separation_age=Decimal("52"),
        inflation_factor=Decimal("1.00"),
        medical_inflation_factor=Decimal("1.00"),
        target_spending_usd=Decimal("60000.00"),
        tax_exempt_muni_interest_usd=Decimal("2000.00"),
        aca_config=cfg.aca_covered_ca,
        strategy=cfg.retirement_strategy,
    )

    res = solve_retirement_year(inp, zero_cash_portfolio)
    assert res.converged is True
    assert res.shortfall_usd == Decimal("0.00")
    assert abs(res.cash_flow_residual_usd) <= Decimal("0.01")
    assert res.aca_result.hit_400_fpl_cliff is False
    # Must NOT be blocked at $0 just because cash_bal == 0!
    assert res.roth_conversion_usd > Decimal("40000.00")
    assert "ACA" in res.roth_conversion_limiter or "Fed" in res.roth_conversion_limiter

    # When ladder is disabled, diagnostic explains why Roth conversion is $0
    disabled_strat = cfg.retirement_strategy.model_copy(
        update={"enable_roth_conversion_ladder": False}
    )
    res_disabled = solve_retirement_year(
        YearSolveInput(
            year=2034,
            filing_status=FilingStatus.MFJ,
            household_size=2,
            member_ages=(52, 50),
            primary_age=Decimal("52"),
            primary_separation_age=Decimal("52"),
            inflation_factor=Decimal("1.00"),
            medical_inflation_factor=Decimal("1.00"),
            target_spending_usd=Decimal("60000.00"),
            aca_config=cfg.aca_covered_ca,
            strategy=disabled_strat,
        ),
        zero_cash_portfolio,
    )
    assert res_disabled.roth_conversion_usd == Decimal("0.00")
    assert res_disabled.roth_conversion_limiter == "Ladder disabled"


def test_rolling_cash_buffer_floor_protects_refills_and_escapes_aca_cliff() -> None:
    cfg = _example_cfg()
    no_roth_strat = cfg.retirement_strategy.model_copy(
        update={"enable_roth_conversion_ladder": False}
    )

    # 1. Floor-Protect: $180k starting cash with $150k floor -> spends only $30k excess cash,
    #    funds remaining spending from high-basis taxable lots, preserves $150k ending cash.
    port_above = PortfolioState(
        cash_treasury_usd=Decimal("180000.00"),
        cash_treasury_ca_exempt_pct=Decimal("0.98"),
        taxable_lots=(
            TaxableLotState(
                "hi_vti", "VTI", date(2024, 1, 10), Decimal("270000.00"), Decimal("300000.00")
            ),
        ),
        traditional_401k_rule55_usd=Decimal("0.00"),
        traditional_other_usd=Decimal("0.00"),
        form_8606_nondeductible_basis_usd=Decimal("0.00"),
        roth_state=RothAccountState(
            total_balance=Decimal("0.00"), original_contributions=Decimal("0.00")
        ),
        hsa_balance_usd=Decimal("0.00"),
        hsa_unreimbursed_receipts_usd=Decimal("0.00"),
    )
    res_protect = solve_retirement_year(
        YearSolveInput(
            year=2034,
            filing_status=FilingStatus.MFJ,
            household_size=2,
            member_ages=(52, 50),
            primary_age=Decimal("52"),
            primary_separation_age=Decimal("52"),
            inflation_factor=Decimal("1.00"),
            medical_inflation_factor=Decimal("1.00"),
            target_spending_usd=Decimal("80000.00"),
            aca_config=cfg.aca_covered_ca,
            strategy=no_roth_strat,
            cash_buffer_floor_usd=Decimal("150000.00"),
        ),
        port_above,
    )
    assert res_protect.converged is True
    assert abs(res_protect.cash_flow_residual_usd) <= Decimal("0.01")
    assert res_protect.withdrawal_cash_treasury_usd == Decimal("30000.00")
    assert res_protect.withdrawal_taxable_gross_usd >= Decimal("50000.00")
    assert res_protect.ending_portfolio.cash_treasury_usd >= Decimal("150000.00")
    assert res_protect.aca_result.hit_400_fpl_cliff is False

    # 2. ACA-Safe Auto-Refill: $100k starting cash with $150k floor -> covers spending AND
    #    auto-refills $50k back to the $150k floor from Taxable Brokerage without hitting cliff.
    port_below = PortfolioState(
        cash_treasury_usd=Decimal("100000.00"),
        cash_treasury_ca_exempt_pct=Decimal("0.98"),
        taxable_lots=(
            TaxableLotState(
                "hi_vti", "VTI", date(2024, 1, 10), Decimal("360000.00"), Decimal("400000.00")
            ),
        ),
        traditional_401k_rule55_usd=Decimal("0.00"),
        traditional_other_usd=Decimal("0.00"),
        form_8606_nondeductible_basis_usd=Decimal("0.00"),
        roth_state=RothAccountState(
            total_balance=Decimal("0.00"), original_contributions=Decimal("0.00")
        ),
        hsa_balance_usd=Decimal("0.00"),
        hsa_unreimbursed_receipts_usd=Decimal("0.00"),
    )
    res_refill = solve_retirement_year(
        YearSolveInput(
            year=2034,
            filing_status=FilingStatus.MFJ,
            household_size=2,
            member_ages=(52, 50),
            primary_age=Decimal("52"),
            primary_separation_age=Decimal("52"),
            inflation_factor=Decimal("1.00"),
            medical_inflation_factor=Decimal("1.00"),
            target_spending_usd=Decimal("80000.00"),
            aca_config=cfg.aca_covered_ca,
            strategy=no_roth_strat,
            cash_buffer_floor_usd=Decimal("150000.00"),
        ),
        port_below,
    )
    assert res_refill.converged is True
    assert abs(res_refill.cash_flow_residual_usd) <= Decimal("0.01")
    assert res_refill.withdrawal_cash_treasury_usd == Decimal("0.00")
    assert res_refill.cash_buffer_refill_usd == Decimal("50000.00")
    assert res_refill.ending_portfolio.cash_treasury_usd >= Decimal("150000.00")
    assert res_refill.aca_result.hit_400_fpl_cliff is False

    # 3. ACA Cliff Escape Hatch: ultra-low-basis taxable lot ($10% basis, 90% gain) cannot fund
    #    $120k spending under the 390% FPL ceiling -> solver dips below $150k cash floor to dodge
    #    the 400% ACA cliff cleanly and does NOT auto-refill over the MAGI cap.
    port_low_basis = PortfolioState(
        cash_treasury_usd=Decimal("150000.00"),
        cash_treasury_ca_exempt_pct=Decimal("0.98"),
        taxable_lots=(
            TaxableLotState(
                "low_amzn", "AMZN", date(2015, 1, 10), Decimal("50000.00"), Decimal("500000.00")
            ),
        ),
        traditional_401k_rule55_usd=Decimal("0.00"),
        traditional_other_usd=Decimal("0.00"),
        form_8606_nondeductible_basis_usd=Decimal("0.00"),
        roth_state=RothAccountState(
            total_balance=Decimal("0.00"), original_contributions=Decimal("0.00")
        ),
        hsa_balance_usd=Decimal("0.00"),
        hsa_unreimbursed_receipts_usd=Decimal("0.00"),
    )
    res_escape = solve_retirement_year(
        YearSolveInput(
            year=2034,
            filing_status=FilingStatus.MFJ,
            household_size=2,
            member_ages=(52, 50),
            primary_age=Decimal("52"),
            primary_separation_age=Decimal("52"),
            inflation_factor=Decimal("1.00"),
            medical_inflation_factor=Decimal("1.00"),
            target_spending_usd=Decimal("120000.00"),
            aca_config=cfg.aca_covered_ca,
            strategy=no_roth_strat,
            cash_buffer_floor_usd=Decimal("150000.00"),
        ),
        port_low_basis,
    )
    assert res_escape.converged is True
    assert abs(res_escape.cash_flow_residual_usd) <= Decimal("0.01")
    assert res_escape.aca_result.hit_400_fpl_cliff is False
    assert res_escape.withdrawal_cash_treasury_usd > Decimal("0.00")
    assert res_escape.ending_portfolio.cash_treasury_usd < Decimal("150000.00")
    assert res_escape.cash_buffer_refill_usd == Decimal("0.00")
