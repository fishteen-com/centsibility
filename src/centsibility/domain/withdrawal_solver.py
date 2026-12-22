"""MAGI-first withdrawal optimizer and cliff-aware fixed-point tax gross-up solver.

Coordinates:
- Pre-59.5 penalty-free liquidity gate (cash/Treasury, high-basis taxable lots, Roth basis/ladder,
  optional Rule of 55 and 72(t) SEPP)
- Covered California 400% FPL cliff avoidance (evaluates MAGI-capped Regime A vs. uncapped Regime B
  so the solver never oscillates across the subsidy cliff)
- Roth Conversion Ladder execution within remaining MAGI / Fed bracket headroom
- Form 8606 pro-rata Traditional IRA basis recovery
- Strict cash-flow conservation identity (<= $0.01 residual whenever portfolio is solvent)
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from centsibility.config import (
    AcaCoveredCaConfig,
    FilingStatus,
    LotSelectionStrategy,
    RetirementStrategyConfig,
    TaxBucket,
)
from centsibility.domain.aca_covered_ca import (
    AcaResult,
    compute_aca_subsidy,
    compute_fpl_usd,
)
from centsibility.domain.liquidity_gate import (
    PENALTY_FREE_AGE,
    RothAccountState,
    TaxableLotState,
    is_rule_of_55_exempt,
    record_roth_conversion,
    sell_taxable_lots,
    withdraw_from_roth,
)
from centsibility.domain.taxes_us_ca import (
    FederalStatusTable,
    IrmaaTier,
    TaxInput,
    TaxResult,
    TaxTables,
    bracket_ceiling_for_rate,
    calculate_taxes,
    compute_form_8606_pro_rata,
    compute_taxable_social_security_federal,
    load_tax_tables,
    zero_pct_ltcg_gross_ceiling,
)
from centsibility.money import HALF, ONE, ZERO, quantize_cents

MAX_SOLVER_ITERATIONS = 30
CONVERGENCE_TOLERANCE = Decimal("0.01")


@dataclass(frozen=True)
class PortfolioState:
    """Aggregate household portfolio balances tracked across simulation years."""

    cash_treasury_usd: Decimal
    cash_treasury_ca_exempt_pct: Decimal
    taxable_lots: tuple[TaxableLotState, ...]
    traditional_401k_rule55_usd: Decimal
    traditional_other_usd: Decimal
    form_8606_nondeductible_basis_usd: Decimal
    roth_state: RothAccountState
    hsa_balance_usd: Decimal
    hsa_unreimbursed_receipts_usd: Decimal
    # Separate Traditional IRA balance (for Form 8606 pro-rata; excludes 401(k)/403(b))
    # When None, defaults to `traditional_other_usd` for backwards compatibility.
    traditional_ira_usd: Decimal | None = None
    # Per-member Form 8606 basis & Traditional IRA balances (optional; keyed by member_id)
    member_trad_ira_balances: tuple[tuple[str, Decimal], ...] = ()
    member_form_8606_basis: tuple[tuple[str, Decimal], ...] = ()
    # Schedule D capital loss carryforwards (IRC §1212(b))
    capital_loss_carryforward_st_usd: Decimal = ZERO
    capital_loss_carryforward_lt_usd: Decimal = ZERO

    @property
    def effective_traditional_ira_usd(self) -> Decimal:
        if self.traditional_ira_usd is not None:
            return quantize_cents(
                min(self.traditional_other_usd, max(ZERO, self.traditional_ira_usd))
            )
        return quantize_cents(self.traditional_other_usd)

    @property
    def taxable_market_value_usd(self) -> Decimal:
        return quantize_cents(sum((lot.market_value for lot in self.taxable_lots), ZERO))

    @property
    def traditional_total_usd(self) -> Decimal:
        return quantize_cents(self.traditional_401k_rule55_usd + self.traditional_other_usd)

    @property
    def total_portfolio_usd(self) -> Decimal:
        return quantize_cents(
            self.cash_treasury_usd
            + self.taxable_market_value_usd
            + self.traditional_total_usd
            + self.roth_state.total_balance
            + self.hsa_balance_usd
        )


@dataclass(frozen=True)
class YearSolveInput:
    """Inputs for solving a single retirement year's withdrawals, conversions, taxes, and ACA."""

    year: int
    filing_status: FilingStatus
    household_size: int
    member_ages: tuple[int, ...]
    primary_age: Decimal
    primary_separation_age: Decimal
    inflation_factor: Decimal
    medical_inflation_factor: Decimal

    # Spending & non-portfolio cash flows
    target_spending_usd: Decimal
    earned_ordinary_income_usd: Decimal = ZERO
    gross_social_security_usd: Decimal = ZERO
    net_rental_cash_flow_usd: Decimal = ZERO

    # Passive portfolio yields arriving in cash (uncontrollable MAGI)
    cash_treasury_interest_usd: Decimal = ZERO
    taxable_qualified_dividends_usd: Decimal = ZERO
    taxable_ordinary_dividends_usd: Decimal = ZERO
    tax_exempt_muni_interest_usd: Decimal = ZERO
    hsa_ca_taxable_income_usd: Decimal = ZERO

    # Real estate tax inputs
    schedule_e_net_fed_usd: Decimal = ZERO
    schedule_e_net_ca_usd: Decimal = ZERO
    sec988_ordinary_fx_usd: Decimal = ZERO
    extra_ltcg_usd: Decimal = ZERO  # e.g., primary home sale taxable gain above IRC §121 exclusion
    foreign_taxable_income_usd: Decimal = ZERO
    foreign_income_tax_paid_usd: Decimal = ZERO
    prior_ftc_carryforward_usd: Decimal = ZERO
    mortgage_interest_paid_fed_usd: Decimal = ZERO
    mortgage_interest_paid_ca_usd: Decimal = ZERO
    property_tax_paid_usd: Decimal = ZERO

    # Mandatory retirement withdrawals & IRMAA lookback
    mandatory_rmd_usd: Decimal = ZERO
    mandatory_sepp_usd: Decimal = ZERO
    magi_two_years_ago_usd: Decimal = ZERO

    # Configuration & optional per-member proration metadata
    aca_config: AcaCoveredCaConfig | None = None
    strategy: RetirementStrategyConfig | None = None
    lot_strategy: LotSelectionStrategy = LotSelectionStrategy.HIGH_BASIS_FIRST
    rule_of_55_account_eligible: bool = False
    cash_buffer_floor_usd: Decimal = ZERO
    member_aca_months: tuple[int, ...] | None = None
    medicare_person_months: int | None = None
    any_member_59_5: bool | None = None
    any_member_65_plus: bool | None = None
    ca_exempt_muni_interest_pct: Decimal = ONE
    # Multi-state & income extensions
    state_code: str = "CA"
    custom_state_effective_rate: Decimal | None = None
    local_tax_rate: Decimal = ZERO
    fica_tax_usd: Decimal = ZERO
    tax_free_income_usd: Decimal = ZERO
    pension_income_usd: Decimal = ZERO


@dataclass(frozen=True)
class YearSolveResult:
    year: int
    regime_used: str  # "aca_magi_capped" | "uncapped"
    converged: bool
    iterations: int

    # Cash sources
    fixed_cash_inflows_usd: Decimal
    withdrawal_cash_treasury_usd: Decimal
    withdrawal_taxable_gross_usd: Decimal
    withdrawal_taxable_basis_usd: Decimal
    taxable_st_gain_loss_usd: Decimal
    taxable_lt_gain_loss_usd: Decimal
    withdrawal_traditional_mandatory_usd: Decimal
    withdrawal_traditional_penalty_free_usd: Decimal
    withdrawal_traditional_penalized_usd: Decimal
    withdrawal_roth_usd: Decimal
    withdrawal_roth_penalized_usd: Decimal
    withdrawal_hsa_usd: Decimal
    roth_conversion_usd: Decimal
    total_withdrawals_usd: Decimal

    # Taxes, ACA, surplus/shortfall
    tax_result: TaxResult
    aca_result: AcaResult
    reinvested_surplus_usd: Decimal
    shortfall_usd: Decimal
    cash_flow_residual_usd: Decimal

    # Updated state after withdrawals, conversions, and surplus reinvestment (pre-growth)
    ending_portfolio: PortfolioState

    # Roth conversion diagnostics
    roth_conversion_limiter: str = ""
    aca_magi_headroom_before_conv_usd: Decimal = ZERO
    fed_bracket_headroom_before_conv_usd: Decimal = ZERO

    # Detailed fixed-inflow & reconciliation components
    inflow_earned_income_usd: Decimal = ZERO
    inflow_social_security_usd: Decimal = ZERO
    inflow_rental_positive_usd: Decimal = ZERO
    inflow_treasury_interest_usd: Decimal = ZERO
    inflow_qualified_dividends_usd: Decimal = ZERO
    inflow_ordinary_dividends_usd: Decimal = ZERO
    inflow_muni_interest_usd: Decimal = ZERO
    rental_outflow_usd: Decimal = ZERO
    aca_target_ceiling_usd: Decimal | None = None
    aca_magi_breakdown: tuple[tuple[str, Decimal], ...] = ()
    cash_buffer_floor_usd: Decimal = ZERO
    cash_buffer_refill_usd: Decimal = ZERO

    @property
    def discretionary_withdrawals_usd(self) -> Decimal:
        return quantize_cents(
            max(ZERO, self.total_withdrawals_usd - self.withdrawal_traditional_mandatory_usd)
        )

    @property
    def taxable_net_gain_loss_usd(self) -> Decimal:
        return quantize_cents(self.taxable_st_gain_loss_usd + self.taxable_lt_gain_loss_usd)

    @property
    def aca_mode_label(self) -> str:
        if self.aca_result.pre_65_covered_count == 0:
            return "Medicare (65+)"
        if self.aca_result.medi_cal_eligible:
            return "Medi-Cal Eligible"
        if self.regime_used == "aca_magi_capped":
            return "ACA Capped"
        if self.aca_result.hit_400_fpl_cliff:
            return "Over 400% Cliff"
        return "Uncapped"

    @property
    def aca_mode_tone(self) -> str:
        if self.aca_result.pre_65_covered_count == 0:
            return "muted"
        if self.aca_result.medi_cal_eligible:
            return "info"
        if self.regime_used == "aca_magi_capped":
            return "ok"
        if self.aca_result.hit_400_fpl_cliff:
            return "err"
        return "info"


def _is_employer_aca_covered(inp: YearSolveInput) -> bool:
    return (
        inp.aca_config is not None
        and inp.aca_config.employer_coverage_until_year is not None
        and inp.year <= inp.aca_config.employer_coverage_until_year
    )


def _drain_traditional_buckets(
    amount: Decimal,
    *,
    trad_ira_rem: Decimal,
    trad_401k_other_rem: Decimal,
    trad_r55: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, Decimal]:
    """Drain up to `amount` from Traditional buckets (IRA -> 401k other -> Rule-of-55 401k).

    Returns `(drawn_total, drawn_ira, new_ira, new_401k_other, new_trad_other, new_r55)`.
    """
    rem = max(ZERO, quantize_cents(amount))
    from_ira = min(rem, trad_ira_rem)
    new_ira = quantize_cents(trad_ira_rem - from_ira)
    rem = quantize_cents(rem - from_ira)

    from_4k = min(rem, trad_401k_other_rem)
    new_4k = quantize_cents(trad_401k_other_rem - from_4k)
    rem = quantize_cents(rem - from_4k)

    from_r55 = min(rem, trad_r55)
    new_r55 = quantize_cents(trad_r55 - from_r55)
    new_trad_other = quantize_cents(new_ira + new_4k)
    drawn_total = quantize_cents(from_ira + from_4k + from_r55)
    return drawn_total, from_ira, new_ira, new_4k, new_trad_other, new_r55


def _tax_gain_harvest_cap(
    inp: YearSolveInput,
    *,
    spouses_65_plus: int,
    base_uncontrollable_magi: Decimal,
    already_realized_pos_cg: Decimal,
    magi_room: Decimal | None,
    tables: TaxTables,
) -> Decimal | None:
    """Compute remaining 0%-Federal-LTCG / ACA gain-harvest cap for TAX_GAIN_HARVEST sales."""
    if inp.lot_strategy is not LotSelectionStrategy.TAX_GAIN_HARVEST:
        return None
    zero_ceil = zero_pct_ltcg_gross_ceiling(
        inp.filing_status,
        inflation_factor=inp.inflation_factor,
        spouses_65_plus=spouses_65_plus,
        tables=tables,
    )
    fed_0_room = max(
        ZERO,
        quantize_cents(zero_ceil - base_uncontrollable_magi - already_realized_pos_cg),
    )
    return fed_0_room if magi_room is None else min(fed_0_room, magi_room)


def _compute_roth_conversion_amount(
    *,
    inp: YearSolveInput,
    strategy: RetirementStrategyConfig | None,
    avail_trad_for_conv: Decimal,
    remaining_gap: Decimal,
    liquid_tax_source: Decimal,
    spouses_65_plus: int,
    mandatory_trad: Decimal,
    st_gl: Decimal,
    lt_gl: Decimal,
    w_trad_free: Decimal,
    w_trad_pen: Decimal,
    w_roth_taxable: Decimal,
    w_hsa_nonqual: Decimal,
    magi_room: Decimal | None,
    tables: TaxTables,
    fed_tbl: FederalStatusTable,
    irmaa_tiers: tuple[IrmaaTier, ...],
) -> tuple[Decimal, str, Decimal]:
    """Compute optimal voluntary Roth conversion amount respecting all active headroom cliffs.

    Returns `(conversion_amount, limiter_label, fed_bracket_headroom_pre_conv)`.
    """
    if strategy is None or not strategy.enable_roth_conversion_ladder:
        return ZERO, "Ladder disabled", ZERO
    if avail_trad_for_conv <= ZERO:
        return ZERO, "No Traditional balance", ZERO
    if remaining_gap > ZERO:
        return ZERO, "Cash shortfall", ZERO
    if liquid_tax_source <= ZERO:
        return ZERO, "No liquid source for conversion tax", ZERO

    bracket_agi_cap = bracket_ceiling_for_rate(
        inp.filing_status,
        strategy.roth_ladder_max_marginal_fed_rate,
        inflation_factor=inp.inflation_factor,
        spouses_65_plus=spouses_65_plus,
        tables=tables,
    )
    pref_income_cur = max(
        ZERO,
        quantize_cents(
            inp.taxable_qualified_dividends_usd
            + max(ZERO, lt_gl)
            + max(ZERO, inp.extra_ltcg_usd)
        ),
    )
    other_ord_pre_ss = quantize_cents(
        inp.earned_ordinary_income_usd
        + inp.pension_income_usd
        + inp.cash_treasury_interest_usd
        + inp.taxable_ordinary_dividends_usd
        + inp.schedule_e_net_fed_usd
        + inp.sec988_ordinary_fx_usd
        + mandatory_trad
        + max(ZERO, st_gl)
        + w_trad_free
        + w_trad_pen
        + w_roth_taxable
        + w_hsa_nonqual
    )
    est_taxable_ss = compute_taxable_social_security_federal(
        inp.gross_social_security_usd,
        other_ord_pre_ss + pref_income_cur + inp.tax_exempt_muni_interest_usd,
        filing_status=inp.filing_status,
        tables=tables,
    )
    current_ordinary_agi = quantize_cents(other_ord_pre_ss + est_taxable_ss)
    current_total_agi = quantize_cents(current_ordinary_agi + pref_income_cur)
    bracket_room = max(ZERO, quantize_cents(bracket_agi_cap - current_ordinary_agi))

    caps: list[tuple[str, Decimal]] = [
        (
            f"Filled to {int(strategy.roth_ladder_max_marginal_fed_rate * 100)}% Fed bracket",
            bracket_room,
        )
    ]
    if magi_room is not None:
        caps.append(("Filled to ACA MAGI cap", magi_room))

    # C3: Protect 0% Federal LTCG band from being pushed into 15% when target <= 12%
    if (
        pref_income_cur > ZERO
        and strategy.roth_ladder_max_marginal_fed_rate <= Decimal("0.12")
    ):
        zero_ltcg_ceil = zero_pct_ltcg_gross_ceiling(
            inp.filing_status,
            inflation_factor=inp.inflation_factor,
            spouses_65_plus=spouses_65_plus,
            tables=tables,
        )
        ltcg_stack_room = max(ZERO, quantize_cents(zero_ltcg_ceil - current_total_agi))
        caps.append(("Capped to protect 0% LTCG band", ltcg_stack_room))

    # C3: Avoid triggering 3.8% NIIT on investment income unless target rate >= 24%
    nii_est = quantize_cents(
        inp.cash_treasury_interest_usd
        + inp.taxable_ordinary_dividends_usd
        + pref_income_cur
        + max(ZERO, st_gl)
        + max(ZERO, inp.schedule_e_net_fed_usd)
    )
    if nii_est > ZERO and strategy.roth_ladder_max_marginal_fed_rate < Decimal("0.24"):
        niit_room = max(ZERO, quantize_cents(fed_tbl.niit_threshold - current_total_agi))
        caps.append(("Capped below NIIT ($250k/$200k)", niit_room))

    # C3: Avoid tripping Medicare IRMAA cliff when any member is >= 63 (2-yr lookback)
    if any(age >= 63 for age in inp.member_ages):
        cur_irmaa_magi = quantize_cents(current_total_agi + inp.tax_exempt_muni_interest_usd)
        next_tier_cap: Decimal | None = None
        for tier in irmaa_tiers:
            if tier.up_to is not None:
                t_cap = quantize_cents(tier.up_to * inp.inflation_factor)
                if cur_irmaa_magi <= t_cap:
                    next_tier_cap = t_cap
                    break
        if next_tier_cap is not None:
            irmaa_room = max(ZERO, quantize_cents(next_tier_cap - cur_irmaa_magi))
            caps.append(("Capped below IRMAA tier cliff", irmaa_room))

    # Joint liquidity check: keep conversion tax payable from liquid sources
    est_combined_marginal = min(
        Decimal("0.45"),
        max(Decimal("0.15"), strategy.roth_ladder_max_marginal_fed_rate + Decimal("0.10")),
    )
    max_conv_by_liquidity = quantize_cents(liquid_tax_source / est_combined_marginal)
    caps.append(("Capped by liquid tax source", max_conv_by_liquidity))
    caps.append(("Converted full Traditional balance", avail_trad_for_conv))

    binding_label, conv_amt = min(caps, key=lambda pair: pair[1])
    if conv_amt > ZERO:
        return quantize_cents(conv_amt), binding_label, bracket_room
    if magi_room is not None and magi_room <= ZERO:
        return ZERO, "ACA target MAGI cap full", bracket_room
    if bracket_room <= ZERO:
        return (
            ZERO,
            f"{int(strategy.roth_ladder_max_marginal_fed_rate * 100)}% Fed bracket full",
            bracket_room,
        )
    return ZERO, f"{binding_label} ($0 room)", bracket_room


def _build_aca_magi_breakdown(
    *,
    inp: YearSolveInput,
    tax_res: TaxResult,
    total_taxable_trad_outflow: Decimal,
    conv_taxable_for_magi: Decimal,
    w_roth_taxable: Decimal,
    w_hsa_nonqual: Decimal,
) -> tuple[tuple[str, Decimal], ...]:
    """Assemble itemized non-zero ACA MAGI lines for audit & drawer inspection."""
    taxable_trad_draws_magi = quantize_cents(
        max(ZERO, total_taxable_trad_outflow - conv_taxable_for_magi)
    )
    net_cap_gain_magi = quantize_cents(tax_res.net_taxable_st_gain + tax_res.net_taxable_lt_gain)
    other_taxable_draws_magi = quantize_cents(w_roth_taxable + w_hsa_nonqual)
    items = (
        ("Earned Income", inp.earned_ordinary_income_usd),
        ("US Treasury / Cash Interest", inp.cash_treasury_interest_usd),
        ("Taxable Qualified Dividends", inp.taxable_qualified_dividends_usd),
        ("Taxable Ordinary Dividends", inp.taxable_ordinary_dividends_usd),
        ("Net Taxable Capital Gains (Sched D)", net_cap_gain_magi),
        ("Capital Loss Deduction (IRS $3k Cap)", -tax_res.capital_loss_ordinary_deduction),
        ("Traditional Draws (Taxable)", taxable_trad_draws_magi),
        ("Roth Conversion (Taxable)", conv_taxable_for_magi),
        ("Taxable Roth / Non-Qual HSA", other_taxable_draws_magi),
        ("Foreign Rental Schedule E (Fed)", inp.schedule_e_net_fed_usd),
        ("Section 988 FX Gain/Loss", inp.sec988_ordinary_fx_usd),
        ("Tax-Exempt Muni Interest", inp.tax_exempt_muni_interest_usd),
        ("Social Security (100% Gross)", inp.gross_social_security_usd),
    )
    return tuple((label, quantize_cents(amt)) for label, amt in items if amt != ZERO)


@dataclass(frozen=True)
class _RegimeBaseline:
    """Invariant per-year baseline values computed once before fixed-point iteration."""

    sale_date: date
    is_59_5: bool
    spouses_65_plus: int
    medicare_count: int
    is_65_plus: bool
    starting_portfolio_total: Decimal
    can_use_rule55: bool
    mandatory_trad: Decimal
    rental_inflow: Decimal
    rental_outflow: Decimal
    effective_spending: Decimal
    fixed_cash_inflows: Decimal
    base_uncontrollable_magi: Decimal
    direct_treasury_int: Decimal
    etf_treasury_dists: tuple[tuple[Decimal, Decimal], ...]


def _compute_regime_baseline(
    inp: YearSolveInput,
    portfolio: PortfolioState,
) -> _RegimeBaseline:
    """Compute invariant baseline inflows, RMDs, ages, and uncontrollable MAGI for one year."""
    sale_date = date(inp.year, 6, 15)
    is_59_5 = (
        inp.any_member_59_5
        if inp.any_member_59_5 is not None
        else (inp.primary_age >= PENALTY_FREE_AGE)
    )
    spouses_65_plus = sum(1 for age in inp.member_ages if age >= 65)
    is_65_plus = (
        inp.any_member_65_plus
        if inp.any_member_65_plus is not None
        else (spouses_65_plus > 0 or inp.primary_age >= Decimal("65"))
    )
    strategy = inp.strategy
    enable_rule55 = bool(strategy.enable_rule_of_55) if strategy else False
    can_use_rule55 = (not is_59_5) and is_rule_of_55_exempt(
        tax_bucket=TaxBucket.TRADITIONAL_401K,
        account_rule_of_55_eligible=inp.rule_of_55_account_eligible,
        strategy_enable_rule_of_55=enable_rule55,
        separation_age=inp.primary_separation_age,
        current_age=inp.primary_age,
    )
    mandatory_trad = quantize_cents(
        min(
            portfolio.traditional_total_usd,
            max(ZERO, inp.mandatory_rmd_usd) + max(ZERO, inp.mandatory_sepp_usd),
        )
    )
    rental_inflow = max(ZERO, inp.net_rental_cash_flow_usd)
    rental_outflow = max(ZERO, -inp.net_rental_cash_flow_usd)
    effective_spending = quantize_cents(inp.target_spending_usd + rental_outflow)
    fixed_cash_inflows = quantize_cents(
        inp.earned_ordinary_income_usd
        + inp.pension_income_usd
        + inp.tax_free_income_usd
        + inp.gross_social_security_usd
        + rental_inflow
        + inp.cash_treasury_interest_usd
        + inp.taxable_qualified_dividends_usd
        + inp.taxable_ordinary_dividends_usd
        + inp.tax_exempt_muni_interest_usd
        + mandatory_trad
    )
    base_uncontrollable_magi = quantize_cents(
        inp.earned_ordinary_income_usd
        + inp.pension_income_usd
        + inp.gross_social_security_usd
        + inp.cash_treasury_interest_usd
        + inp.taxable_qualified_dividends_usd
        + inp.taxable_ordinary_dividends_usd
        + inp.tax_exempt_muni_interest_usd
        + inp.schedule_e_net_fed_usd
        + inp.sec988_ordinary_fx_usd
        + max(ZERO, inp.extra_ltcg_usd)
        + mandatory_trad
    )
    if portfolio.cash_treasury_ca_exempt_pct == ONE:
        direct_treasury_int = inp.cash_treasury_interest_usd
        etf_treasury_dists: tuple[tuple[Decimal, Decimal], ...] = ()
    else:
        direct_treasury_int = ZERO
        etf_treasury_dists = (
            ((inp.cash_treasury_interest_usd, portfolio.cash_treasury_ca_exempt_pct),)
            if inp.cash_treasury_interest_usd > ZERO
            else ()
        )
    return _RegimeBaseline(
        sale_date=sale_date,
        is_59_5=is_59_5,
        spouses_65_plus=spouses_65_plus,
        medicare_count=spouses_65_plus,
        is_65_plus=is_65_plus,
        starting_portfolio_total=portfolio.total_portfolio_usd,
        can_use_rule55=can_use_rule55,
        mandatory_trad=mandatory_trad,
        rental_inflow=rental_inflow,
        rental_outflow=rental_outflow,
        effective_spending=effective_spending,
        fixed_cash_inflows=fixed_cash_inflows,
        base_uncontrollable_magi=base_uncontrollable_magi,
        direct_treasury_int=direct_treasury_int,
        etf_treasury_dists=etf_treasury_dists,
    )


@dataclass(frozen=True)
class _Form8606Outcome:
    """Result of applying IRS Form 8606 pro-rata rule and recording any Roth conversion cohort."""

    new_basis_8606: Decimal
    total_taxable_trad_outflow: Decimal
    conv_taxable_for_magi: Decimal
    roth_state: RothAccountState


def _apply_form_8606_and_record_conversion(
    *,
    tax_year: int,
    total_trad_outflow: Decimal,
    ira_outflow: Decimal,
    trad_ira_rem: Decimal,
    basis_8606: Decimal,
    roth_conversion: Decimal,
    roth_state: RothAccountState,
) -> _Form8606Outcome:
    """Apply IRC §408(d)(2) pro-rata rule to IRAs only and split Roth conversion cohort."""
    non_ira_trad_outflow = quantize_cents(max(ZERO, total_trad_outflow - ira_outflow))
    ira_eoy_plus_outflow = quantize_cents(trad_ira_rem + ira_outflow)
    f8606 = compute_form_8606_pro_rata(
        distribution_amount=ira_outflow,
        nondeductible_basis=basis_8606,
        total_trad_ira_value_including_distribution=ira_eoy_plus_outflow,
    )
    total_taxable_trad_outflow = quantize_cents(f8606.taxable_amount + non_ira_trad_outflow)
    conv_taxable_for_magi = ZERO
    updated_roth = roth_state
    if roth_conversion > ZERO and total_trad_outflow > ZERO:
        nontax_ratio = f8606.nontaxable_return_of_basis / total_trad_outflow
        conv_nontax = quantize_cents(roth_conversion * nontax_ratio)
        conv_taxable = quantize_cents(roth_conversion - conv_nontax)
        conv_taxable_for_magi = conv_taxable
        updated_roth = record_roth_conversion(
            roth_state,
            tax_year=tax_year,
            taxable_converted=conv_taxable,
            nontaxable_converted=conv_nontax,
        )
    return _Form8606Outcome(
        new_basis_8606=f8606.remaining_nondeductible_basis,
        total_taxable_trad_outflow=total_taxable_trad_outflow,
        conv_taxable_for_magi=conv_taxable_for_magi,
        roth_state=updated_roth,
    )


def _solve_single_regime(
    *,
    inp: YearSolveInput,
    portfolio: PortfolioState,
    aca_magi_cap: Decimal | None,
    regime_name: str,
) -> YearSolveResult:
    """Run damped fixed-point solver under either a MAGI-capped or uncapped withdrawal regime."""
    base = _compute_regime_baseline(inp, portfolio)
    sale_date = base.sale_date
    is_59_5 = base.is_59_5
    spouses_65_plus = base.spouses_65_plus
    medicare_count = base.medicare_count
    is_65_plus = base.is_65_plus
    starting_portfolio_total = base.starting_portfolio_total
    can_use_rule55 = base.can_use_rule55
    mandatory_trad = base.mandatory_trad
    rental_inflow = base.rental_inflow
    rental_outflow = base.rental_outflow
    effective_spending = base.effective_spending
    fixed_cash_inflows = base.fixed_cash_inflows
    base_uncontrollable_magi = base.base_uncontrollable_magi
    direct_treasury_int = base.direct_treasury_int
    etf_treasury_dists = base.etf_treasury_dists

    tables = load_tax_tables()
    fed_tbl = tables.federal_for(inp.filing_status)
    irmaa_tiers = tables.irmaa_for(inp.filing_status)
    strategy = inp.strategy

    est_tax_and_aca = ZERO
    prev_delta: Decimal | None = None
    converged = False

    # Variables populated on each iteration
    final_result: YearSolveResult | None = None

    for it in range(1, MAX_SOLVER_ITERATIONS + 1):
        total_cash_needed = quantize_cents(effective_spending + est_tax_and_aca)
        cash_gap = max(ZERO, quantize_cents(total_cash_needed - fixed_cash_inflows))

        # Copy mutable working balances for this iteration
        cash_bal = portfolio.cash_treasury_usd
        lots = portfolio.taxable_lots
        trad_r55 = portfolio.traditional_401k_rule55_usd
        trad_other = portfolio.traditional_other_usd
        trad_ira_rem = portfolio.effective_traditional_ira_usd
        trad_401k_other_rem = quantize_cents(max(ZERO, trad_other - trad_ira_rem))
        basis_8606 = portfolio.form_8606_nondeductible_basis_usd
        roth = portfolio.roth_state
        hsa_bal = portfolio.hsa_balance_usd
        hsa_receipts = portfolio.hsa_unreimbursed_receipts_usd

        # Deduct mandatory RMD/SEPP from Traditional (IRA first, then 401k/other)
        _, ira_outflow, trad_ira_rem, trad_401k_other_rem, trad_other, trad_r55 = (
            _drain_traditional_buckets(
                mandatory_trad,
                trad_ira_rem=trad_ira_rem,
                trad_401k_other_rem=trad_401k_other_rem,
                trad_r55=trad_r55,
            )
        )

        remaining_gap = cash_gap
        magi_room: Decimal | None = (
            None
            if aca_magi_cap is None
            else max(ZERO, quantize_cents(aca_magi_cap - base_uncontrollable_magi))
        )

        # Track withdrawals for this iteration
        w_cash = ZERO
        w_tax_gross = ZERO
        w_tax_basis = ZERO
        st_gl = ZERO
        lt_gl = ZERO
        w_trad_free = ZERO
        w_trad_pen = ZERO
        w_roth = ZERO
        w_roth_pen = ZERO
        w_roth_taxable = ZERO
        w_hsa = ZERO
        w_hsa_nonqual = ZERO

        # 1. Cash / US Treasury buffer ($0 MAGI, penalty-free)
        #    When a rolling cash buffer floor is configured, spend only excess cash above the
        #    floor first so the reserve stays intact during normal years.
        cash_floor = max(ZERO, quantize_cents(inp.cash_buffer_floor_usd))
        excess_cash = max(ZERO, quantize_cents(cash_bal - cash_floor))
        if remaining_gap > ZERO and excess_cash > ZERO:
            draw = min(remaining_gap, excess_cash)
            w_cash = quantize_cents(draw)
            cash_bal = quantize_cents(cash_bal - draw)
            remaining_gap = quantize_cents(remaining_gap - draw)

        # 2. Taxable brokerage lots (respects chosen strategy + MAGI/0%-LTCG cap if set)
        if remaining_gap > ZERO and lots:
            harvest_cap = _tax_gain_harvest_cap(
                inp,
                spouses_65_plus=spouses_65_plus,
                base_uncontrollable_magi=base_uncontrollable_magi,
                already_realized_pos_cg=ZERO,
                magi_room=magi_room,
                tables=tables,
            )
            sale = sell_taxable_lots(
                lots,
                proceeds_needed=remaining_gap,
                sale_date=sale_date,
                strategy=inp.lot_strategy,
                max_net_gain_allowed=magi_room,
                gain_harvest_cap=harvest_cap,
            )
            w_tax_gross = sale.gross_proceeds
            w_tax_basis = sale.cost_basis_recovered
            st_gl = sale.short_term_gain_loss
            lt_gl = sale.long_term_gain_loss
            lots = sale.ending_lots
            remaining_gap = quantize_cents(max(ZERO, remaining_gap - w_tax_gross))
            if magi_room is not None:
                net_gain = quantize_cents(st_gl + lt_gl)
                magi_room = max(ZERO, quantize_cents(magi_room - max(ZERO, net_gain)))

        # 2b. Protected cash buffer escape hatch ($0 MAGI): dip below floor if taxable lots
        #     were exhausted or capped by ACA MAGI so we never trip a cliff or raid Roth early.
        if remaining_gap > ZERO and cash_bal > ZERO:
            dip = min(remaining_gap, cash_bal)
            w_cash = quantize_cents(w_cash + dip)
            cash_bal = quantize_cents(cash_bal - dip)
            remaining_gap = quantize_cents(remaining_gap - dip)

        # 3. Pre-59.5 vs Post-59.5 penalty-free sources
        if not is_59_5:
            # 3a. Penalty-free Roth (original contributions + seasoned 5-yr conversions; $0 MAGI)
            if remaining_gap > ZERO and roth.total_balance > ZERO:
                roth_draw = withdraw_from_roth(
                    roth,
                    amount=remaining_gap,
                    current_year=inp.year,
                    owner_age=inp.primary_age,
                    allow_penalized=False,
                )
                w_roth = roth_draw.total_withdrawn
                roth = roth_draw.ending_state
                remaining_gap = quantize_cents(max(ZERO, remaining_gap - w_roth))

            # 3b. HSA qualified medical reimbursement ($0 MAGI, $0 penalty)
            if remaining_gap > ZERO and hsa_bal > ZERO and hsa_receipts > ZERO:
                draw = min(remaining_gap, hsa_bal, hsa_receipts)
                w_hsa = quantize_cents(draw)
                hsa_bal = quantize_cents(hsa_bal - draw)
                hsa_receipts = quantize_cents(hsa_receipts - draw)
                remaining_gap = quantize_cents(remaining_gap - draw)

            # 3c. Rule of 55 eligible 401(k) (penalty-free ordinary income, respects magi_room)
            if remaining_gap > ZERO and can_use_rule55 and trad_r55 > ZERO:
                cap = trad_r55 if magi_room is None else min(trad_r55, magi_room)
                draw = min(remaining_gap, cap)
                if draw > ZERO:
                    w_trad_free = quantize_cents(draw)
                    trad_r55 = quantize_cents(trad_r55 - draw)
                    remaining_gap = quantize_cents(remaining_gap - draw)
                    if magi_room is not None:
                        magi_room = max(ZERO, quantize_cents(magi_room - draw))

            # 3d. Uncapped last-resort penalized draws (ONLY when aca_magi_cap is None)
            if remaining_gap > ZERO and aca_magi_cap is None:
                # Try remaining taxable lots without gain cap
                if lots:
                    sale2 = sell_taxable_lots(
                        lots,
                        proceeds_needed=remaining_gap,
                        sale_date=sale_date,
                        strategy=inp.lot_strategy,
                        max_net_gain_allowed=None,
                    )
                    w_tax_gross = quantize_cents(w_tax_gross + sale2.gross_proceeds)
                    w_tax_basis = quantize_cents(w_tax_basis + sale2.cost_basis_recovered)
                    st_gl = quantize_cents(st_gl + sale2.short_term_gain_loss)
                    lt_gl = quantize_cents(lt_gl + sale2.long_term_gain_loss)
                    lots = sale2.ending_lots
                    remaining_gap = quantize_cents(max(ZERO, remaining_gap - sale2.gross_proceeds))

                # Forced penalized Traditional withdrawals (10% Fed + 2.5% CA)
                if remaining_gap > ZERO and (trad_other + trad_r55) > ZERO:
                    drawn, draw_i, trad_ira_rem, trad_401k_other_rem, trad_other, trad_r55 = (
                        _drain_traditional_buckets(
                            remaining_gap,
                            trad_ira_rem=trad_ira_rem,
                            trad_401k_other_rem=trad_401k_other_rem,
                            trad_r55=trad_r55,
                        )
                    )
                    remaining_gap = quantize_cents(remaining_gap - drawn)
                    ira_outflow = quantize_cents(ira_outflow + draw_i)
                    w_trad_pen = drawn

                # Forced penalized Roth (unseasoned conversions / earnings)
                if remaining_gap > ZERO and roth.total_balance > ZERO:
                    roth_pen = withdraw_from_roth(
                        roth,
                        amount=remaining_gap,
                        current_year=inp.year,
                        owner_age=inp.primary_age,
                        allow_penalized=True,
                    )
                    w_roth = quantize_cents(w_roth + roth_pen.total_withdrawn)
                    w_roth_pen = quantize_cents(w_roth_pen + roth_pen.penalty_base_amount)
                    w_roth_taxable = quantize_cents(
                        w_roth_taxable + roth_pen.taxable_ordinary_income
                    )
                    roth = roth_pen.ending_state
                    remaining_gap = quantize_cents(
                        max(ZERO, remaining_gap - roth_pen.total_withdrawn)
                    )
        else:
            # Post-59.5 penalty-free order: Traditional -> Roth -> HSA (receipts first, then excess)
            if remaining_gap > ZERO and (trad_other + trad_r55) > ZERO:
                avail_trad = quantize_cents(trad_other + trad_r55)
                cap = avail_trad if magi_room is None else min(avail_trad, magi_room)
                draw = min(remaining_gap, cap)
                if draw > ZERO:
                    drawn, from_ira, trad_ira_rem, trad_401k_other_rem, trad_other, trad_r55 = (
                        _drain_traditional_buckets(
                            draw,
                            trad_ira_rem=trad_ira_rem,
                            trad_401k_other_rem=trad_401k_other_rem,
                            trad_r55=trad_r55,
                        )
                    )
                    ira_outflow = quantize_cents(ira_outflow + from_ira)
                    w_trad_free = drawn
                    remaining_gap = quantize_cents(remaining_gap - drawn)
                    if magi_room is not None:
                        magi_room = max(ZERO, quantize_cents(magi_room - drawn))

            if remaining_gap > ZERO and roth.total_balance > ZERO:
                roth_draw = withdraw_from_roth(
                    roth,
                    amount=remaining_gap,
                    current_year=inp.year,
                    owner_age=inp.primary_age,
                    allow_penalized=False,
                )
                w_roth = roth_draw.total_withdrawn
                roth = roth_draw.ending_state
                remaining_gap = quantize_cents(max(ZERO, remaining_gap - w_roth))

            # H10: HSA qualified reimbursement up to receipts ($0 tax, $0 MAGI)
            if remaining_gap > ZERO and hsa_bal > ZERO and hsa_receipts > ZERO:
                qual_draw = min(remaining_gap, hsa_bal, hsa_receipts)
                w_hsa = quantize_cents(qual_draw)
                hsa_bal = quantize_cents(hsa_bal - qual_draw)
                hsa_receipts = quantize_cents(hsa_receipts - qual_draw)
                remaining_gap = quantize_cents(remaining_gap - qual_draw)

            # Excess non-qualified HSA draw: ordinary Federal income (+ 20% Fed penalty if < 65)
            if remaining_gap > ZERO and hsa_bal > ZERO and (is_65_plus or aca_magi_cap is None):
                hsa_cap = hsa_bal if magi_room is None else min(hsa_bal, magi_room)
                nonqual_draw = min(remaining_gap, hsa_cap)
                if nonqual_draw > ZERO:
                    w_hsa_nonqual = quantize_cents(nonqual_draw)
                    w_hsa = quantize_cents(w_hsa + nonqual_draw)
                    hsa_bal = quantize_cents(hsa_bal - nonqual_draw)
                    remaining_gap = quantize_cents(remaining_gap - nonqual_draw)
                    if magi_room is not None:
                        magi_room = max(ZERO, quantize_cents(magi_room - nonqual_draw))

        # 3e. ACA-safe rolling cash buffer auto-refill (Option A):
        #     If cash is below `cash_floor` after covering spending (and after accounting for any
        #     natural inflow surplus), top up cash from Taxable Brokerage within remaining ACA
        #     MAGI headroom without ever tripping the 400% FPL cliff or retirement accounts.
        cash_buffer_refill = ZERO
        if remaining_gap == ZERO and cash_floor > ZERO and lots:
            incoming_surplus = max(ZERO, quantize_cents(fixed_cash_inflows - total_cash_needed))
            projected_cash = quantize_cents(cash_bal + incoming_surplus)
            refill_need = quantize_cents(max(ZERO, cash_floor - projected_cash))
            if refill_need > ZERO:
                refill_harvest_cap = _tax_gain_harvest_cap(
                    inp,
                    spouses_65_plus=spouses_65_plus,
                    base_uncontrollable_magi=base_uncontrollable_magi,
                    already_realized_pos_cg=max(ZERO, quantize_cents(st_gl + lt_gl)),
                    magi_room=magi_room,
                    tables=tables,
                )
                refill_sale = sell_taxable_lots(
                    lots,
                    proceeds_needed=refill_need,
                    sale_date=sale_date,
                    strategy=inp.lot_strategy,
                    max_net_gain_allowed=magi_room,
                    gain_harvest_cap=refill_harvest_cap,
                )
                if refill_sale.gross_proceeds > ZERO:
                    cash_buffer_refill = refill_sale.gross_proceeds
                    w_tax_gross = quantize_cents(w_tax_gross + refill_sale.gross_proceeds)
                    w_tax_basis = quantize_cents(w_tax_basis + refill_sale.cost_basis_recovered)
                    st_gl = quantize_cents(st_gl + refill_sale.short_term_gain_loss)
                    lt_gl = quantize_cents(lt_gl + refill_sale.long_term_gain_loss)
                    lots = refill_sale.ending_lots
                    if magi_room is not None:
                        refill_gl = quantize_cents(
                            refill_sale.short_term_gain_loss + refill_sale.long_term_gain_loss
                        )
                        magi_room = max(ZERO, quantize_cents(magi_room - max(ZERO, refill_gl)))

        # 4. Voluntary Roth Conversion Ladder (respects ACA cap, ordinary bracket, LTCG stacking,
        #    NIIT threshold, IRMAA tier ceiling, and liquid tax funding)
        aca_headroom_pre_conv = magi_room if magi_room is not None else ZERO
        avail_trad_for_conv = quantize_cents(trad_other + trad_r55)
        taxable_liquid_rem = quantize_cents(sum((lot.market_value for lot in lots), ZERO))
        roth_free_rem = roth.penalty_free_available(inp.year, inp.primary_age)
        # Allow paying conversion tax from Cash, penalty-free Roth, OR remaining Taxable brokerage
        liquid_tax_source = quantize_cents(cash_bal + roth_free_rem + taxable_liquid_rem)

        roth_conversion, roth_limiter, bracket_headroom_pre_conv = _compute_roth_conversion_amount(
            inp=inp,
            strategy=strategy,
            avail_trad_for_conv=avail_trad_for_conv,
            remaining_gap=remaining_gap,
            liquid_tax_source=liquid_tax_source,
            spouses_65_plus=spouses_65_plus,
            mandatory_trad=mandatory_trad,
            st_gl=st_gl,
            lt_gl=lt_gl,
            w_trad_free=w_trad_free,
            w_trad_pen=w_trad_pen,
            w_roth_taxable=w_roth_taxable,
            w_hsa_nonqual=w_hsa_nonqual,
            magi_room=magi_room,
            tables=tables,
            fed_tbl=fed_tbl,
            irmaa_tiers=irmaa_tiers,
        )
        if roth_conversion > ZERO:
            _, from_ira, trad_ira_rem, trad_401k_other_rem, trad_other, trad_r55 = (
                _drain_traditional_buckets(
                    roth_conversion,
                    trad_ira_rem=trad_ira_rem,
                    trad_401k_other_rem=trad_401k_other_rem,
                    trad_r55=trad_r55,
                )
            )
            ira_outflow = quantize_cents(ira_outflow + from_ira)

        # 5. Apply IRS Form 8606 pro-rata rule strictly to Traditional IRA distributions/conversions
        total_trad_outflow = quantize_cents(
            mandatory_trad + w_trad_free + w_trad_pen + roth_conversion
        )
        f8606_out = _apply_form_8606_and_record_conversion(
            tax_year=inp.year,
            total_trad_outflow=total_trad_outflow,
            ira_outflow=ira_outflow,
            trad_ira_rem=trad_ira_rem,
            basis_8606=basis_8606,
            roth_conversion=roth_conversion,
            roth_state=roth,
        )
        new_basis_8606 = f8606_out.new_basis_8606
        total_taxable_trad_outflow = f8606_out.total_taxable_trad_outflow
        conv_taxable_for_magi = f8606_out.conv_taxable_for_magi
        roth = f8606_out.roth_state

        # 6. Compute exact US Federal + California taxes and Covered CA ACA
        tax_input = TaxInput(
            tax_year=inp.year,
            filing_status=inp.filing_status,
            inflation_factor=inp.inflation_factor,
            ordinary_income=quantize_cents(
                inp.earned_ordinary_income_usd
                + inp.pension_income_usd
                + total_taxable_trad_outflow
                + w_roth_taxable
                + inp.sec988_ordinary_fx_usd
            ),
            ordinary_investment_interest=inp.taxable_ordinary_dividends_usd,
            short_term_capital_gains=st_gl,
            long_term_capital_gains=quantize_cents(lt_gl + max(ZERO, inp.extra_ltcg_usd)),
            prior_st_loss_carryforward=portfolio.capital_loss_carryforward_st_usd,
            prior_lt_loss_carryforward=portfolio.capital_loss_carryforward_lt_usd,
            qualified_dividends=inp.taxable_qualified_dividends_usd,
            us_treasury_direct_interest=direct_treasury_int,
            treasury_etf_distributions=etf_treasury_dists,
            tax_exempt_muni_interest=inp.tax_exempt_muni_interest_usd,
            ca_exempt_muni_interest_pct=inp.ca_exempt_muni_interest_pct,
            gross_social_security=inp.gross_social_security_usd,
            schedule_e_net_fed=inp.schedule_e_net_fed_usd,
            schedule_e_net_ca=inp.schedule_e_net_ca_usd,
            hsa_ca_taxable_income=inp.hsa_ca_taxable_income_usd,
            hsa_nonqualified_withdrawal_total=w_hsa_nonqual,
            hsa_nonqualified_withdrawal_pre65=(ZERO if is_65_plus else w_hsa_nonqual),
            foreign_taxable_income_usd=inp.foreign_taxable_income_usd,
            foreign_income_tax_paid_usd=inp.foreign_income_tax_paid_usd,
            prior_ftc_carryforward_usd=inp.prior_ftc_carryforward_usd,
            mortgage_interest_paid_fed=inp.mortgage_interest_paid_fed_usd,
            mortgage_interest_paid_ca=inp.mortgage_interest_paid_ca_usd,
            property_tax_paid=inp.property_tax_paid_usd,
            early_traditional_withdrawal_unexempt=w_trad_pen,
            unseasoned_roth_conversion_withdrawal=w_roth_pen,
            spouses_age_65_plus=spouses_65_plus,
            medicare_enrolled_count=medicare_count,
            medicare_person_months=inp.medicare_person_months,
            magi_two_years_ago=inp.magi_two_years_ago_usd,
            state_code=inp.state_code,
            custom_state_effective_rate=inp.custom_state_effective_rate,
            local_tax_rate=inp.local_tax_rate,
            retirement_distributions_exemptable=quantize_cents(
                total_taxable_trad_outflow + max(ZERO, inp.pension_income_usd)
            ),
            fica_tax_usd=inp.fica_tax_usd,
        )
        tax_res = calculate_taxes(tax_input, tables=tables)

        if inp.aca_config is not None and not _is_employer_aca_covered(inp):
            aca_res = compute_aca_subsidy(
                aca_magi=tax_res.aca_magi,
                household_size=inp.household_size,
                member_ages=inp.member_ages,
                config=inp.aca_config,
                inflation_factor=inp.inflation_factor,
                medical_inflation_factor=inp.medical_inflation_factor,
                member_aca_months=inp.member_aca_months,
                state_code=inp.state_code,
            )
        else:
            aca_res = AcaResult.inactive()

        actual_tax_and_aca = quantize_cents(
            tax_res.federal_total_tax
            + tax_res.ca_total_tax
            + tax_res.fica_tax
            + tax_res.irmaa.total_medicare_part_b_and_irmaa_annual_usd
            + aca_res.net_premium_annual_usd
        )

        extra_withdrawals = quantize_cents(
            w_cash + w_tax_gross + w_trad_free + w_trad_pen + w_roth + w_hsa
        )
        total_sources = quantize_cents(fixed_cash_inflows + extra_withdrawals)
        total_uses = quantize_cents(effective_spending + actual_tax_and_aca)

        diff = quantize_cents(total_sources - total_uses)
        if diff >= ZERO:
            surplus = diff
            shortfall = ZERO
            ending_cash = quantize_cents(cash_bal + surplus)
        else:
            surplus = ZERO
            shortfall = abs(diff)
            ending_cash = cash_bal

        ending_portfolio = replace(
            portfolio,
            cash_treasury_usd=ending_cash,
            taxable_lots=lots,
            traditional_401k_rule55_usd=trad_r55,
            traditional_other_usd=trad_other,
            form_8606_nondeductible_basis_usd=new_basis_8606,
            roth_state=roth,
            hsa_balance_usd=hsa_bal,
            hsa_unreimbursed_receipts_usd=hsa_receipts,
            traditional_ira_usd=(
                trad_ira_rem if portfolio.traditional_ira_usd is not None else None
            ),
            capital_loss_carryforward_st_usd=tax_res.capital_loss_carryforward_st,
            capital_loss_carryforward_lt_usd=tax_res.capital_loss_carryforward_lt,
        )

        # C4: Independent balance-sheet accounting conservation residual (NOT a tautology).
        # Verifies Starting Portfolio - Ending Portfolio + Non-Portfolio Inflows - Total Uses
        # + Shortfall == 0.00 across every bucket (cash, lots, Traditional, Roth, HSA, conversions).
        non_portfolio_inflows = quantize_cents(fixed_cash_inflows - mandatory_trad)
        portfolio_net_draw = quantize_cents(
            starting_portfolio_total - ending_portfolio.total_portfolio_usd
        )
        residual = quantize_cents(
            portfolio_net_draw + non_portfolio_inflows - total_uses + shortfall
        )

        delta = quantize_cents(actual_tax_and_aca - est_tax_and_aca)
        # Converge cleanly with zero shortfall: stop within $0.01 when delta <= 0 (or within
        # $0.05 after damping >= 15 iterations so rounding dust lands in surplus, never shortfall);
        # when remaining_gap > 0 (truly exhausted under this regime), require taxes to have settled.
        converged = (
            delta == ZERO
            or (Decimal("-0.01") <= delta <= ZERO)
            or (it >= 15 and Decimal("-0.10") <= delta <= ZERO)
            or (remaining_gap > ZERO and abs(delta) <= CONVERGENCE_TOLERANCE)
        )

        magi_breakdown = _build_aca_magi_breakdown(
            inp=inp,
            tax_res=tax_res,
            total_taxable_trad_outflow=total_taxable_trad_outflow,
            conv_taxable_for_magi=conv_taxable_for_magi,
            w_roth_taxable=w_roth_taxable,
            w_hsa_nonqual=w_hsa_nonqual,
        )

        final_result = YearSolveResult(
            year=inp.year,
            regime_used=regime_name,
            converged=converged,
            iterations=it,
            fixed_cash_inflows_usd=fixed_cash_inflows,
            withdrawal_cash_treasury_usd=w_cash,
            withdrawal_taxable_gross_usd=w_tax_gross,
            withdrawal_taxable_basis_usd=w_tax_basis,
            taxable_st_gain_loss_usd=st_gl,
            taxable_lt_gain_loss_usd=lt_gl,
            withdrawal_traditional_mandatory_usd=mandatory_trad,
            withdrawal_traditional_penalty_free_usd=w_trad_free,
            withdrawal_traditional_penalized_usd=w_trad_pen,
            withdrawal_roth_usd=w_roth,
            withdrawal_roth_penalized_usd=w_roth_pen,
            withdrawal_hsa_usd=w_hsa,
            roth_conversion_usd=roth_conversion,
            total_withdrawals_usd=quantize_cents(mandatory_trad + extra_withdrawals),
            tax_result=tax_res,
            aca_result=aca_res,
            reinvested_surplus_usd=surplus,
            shortfall_usd=shortfall,
            cash_flow_residual_usd=residual,
            ending_portfolio=ending_portfolio,
            roth_conversion_limiter=roth_limiter,
            aca_magi_headroom_before_conv_usd=aca_headroom_pre_conv,
            fed_bracket_headroom_before_conv_usd=bracket_headroom_pre_conv,
            inflow_earned_income_usd=inp.earned_ordinary_income_usd,
            inflow_social_security_usd=inp.gross_social_security_usd,
            inflow_rental_positive_usd=rental_inflow,
            inflow_treasury_interest_usd=inp.cash_treasury_interest_usd,
            inflow_qualified_dividends_usd=inp.taxable_qualified_dividends_usd,
            inflow_ordinary_dividends_usd=inp.taxable_ordinary_dividends_usd,
            inflow_muni_interest_usd=inp.tax_exempt_muni_interest_usd,
            rental_outflow_usd=rental_outflow,
            aca_target_ceiling_usd=(
                quantize_cents(aca_res.fpl_usd * inp.aca_config.target_fpl_ceiling_pct)
                if (inp.aca_config is not None and aca_res.pre_65_covered_count > 0)
                else None
            ),
            aca_magi_breakdown=magi_breakdown,
            cash_buffer_floor_usd=cash_floor,
            cash_buffer_refill_usd=min(cash_buffer_refill, surplus),
        )

        if converged:
            break

        # Adaptive damping if delta oscillates across a bracket or 1-cent rounding boundary
        if it >= 15 and abs(delta) <= Decimal("0.10") and remaining_gap == ZERO:
            # Step slightly above the upper oscillation bound so tiny dust lands in surplus
            est_tax_and_aca = quantize_cents(
                max(est_tax_and_aca, actual_tax_and_aca) + Decimal("0.05")
            )
        elif it == MAX_SOLVER_ITERATIONS - 1 and remaining_gap == ZERO:
            est_tax_and_aca = quantize_cents(
                max(est_tax_and_aca, actual_tax_and_aca) + Decimal("1.00")
            )
        elif prev_delta is not None and ((delta > ZERO) != (prev_delta > ZERO)):
            if abs(delta) <= Decimal("0.02") and delta > ZERO:
                est_tax_and_aca = quantize_cents(est_tax_and_aca + Decimal("0.01"))
            else:
                est_tax_and_aca = quantize_cents(
                    (est_tax_and_aca + actual_tax_and_aca) * HALF
                )
        else:
            est_tax_and_aca = actual_tax_and_aca
        prev_delta = delta

    assert final_result is not None
    return final_result


def solve_retirement_year(
    inp: YearSolveInput,
    portfolio: PortfolioState,
) -> YearSolveResult:
    """Solve one retirement year using MAGI-first cliff-aware optimization."""
    has_aca_member = (
        any(m > 0 for m in inp.member_aca_months)
        if inp.member_aca_months is not None
        else any(age < 65 for age in inp.member_ages)
    )
    aca_active = (
        inp.aca_config is not None
        and inp.aca_config.enabled
        and not _is_employer_aca_covered(inp)
        and has_aca_member
    )

    if aca_active and inp.aca_config is not None and not inp.aca_config.enhanced_8_5_cap_enabled:
        fpl = compute_fpl_usd(inp.household_size, inflation_factor=inp.inflation_factor)
        target_cap = quantize_cents(fpl * inp.aca_config.target_fpl_ceiling_pct)

        # Regime A: Strictly stay under target FPL ceiling (below 400% ACA subsidy cliff)
        regime_a = _solve_single_regime(
            inp=inp,
            portfolio=portfolio,
            aca_magi_cap=target_cap,
            regime_name="aca_magi_capped",
        )
        # Regime B: Uncapped fallback (used if Regime A cannot fund spending or costs more)
        regime_b = _solve_single_regime(
            inp=inp,
            portfolio=portfolio,
            aca_magi_cap=None,
            regime_name="uncapped",
        )

        if regime_a.shortfall_usd == ZERO:
            cost_a = (
                regime_a.tax_result.total_tax_penalties_and_irmaa
                + regime_a.aca_result.net_premium_annual_usd
            )
            cost_b = (
                regime_b.tax_result.total_tax_penalties_and_irmaa
                + regime_b.aca_result.net_premium_annual_usd
            )
            if cost_a <= cost_b or regime_b.aca_result.hit_400_fpl_cliff:
                return regime_a
        return regime_b

    return _solve_single_regime(
        inp=inp,
        portfolio=portfolio,
        aca_magi_cap=None,
        regime_name="uncapped",
    )
