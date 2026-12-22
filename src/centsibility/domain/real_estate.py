"""Pure-Decimal Primary CA Residence and Out-of-Country Rental Property engines.

Covers:
1. Primary Residence (California):
   - Fixed nominal Mortgage P&I (0% inflation) with hard payoff end_date
   - Prop 13 property tax capped at min(CPI, 2%/yr) + parcel assessments
   - Insurance & maintenance at CPI + spread
   - Federal ($750k cap) vs. CA ($1M cap) deductible mortgage interest
2. Out-of-Country Rental Property:
   - Native-currency cash flow (Rent - P&I - OpEx - Foreign Tax) vs. Schedule E taxable income
   - Dual straight-line ADS depreciation (building only, excl. land, mid-month convention):
     30-year Federal (post-2017; 40-yr pre-2018) vs. 40-year California FTB non-conformity
   - Independent Federal & California Form 8582 Passive Activity Loss (PAL) carryforwards
   - Foreign tax paid in USD for Federal Form 1116 FTC vs. California itemized-only treatment
   - IRC Section 988 ordinary FX gain/loss calculation & warnings on mortgage principal paydowns,
     refinance, or sale
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from centsibility.config import (
    FilingStatus,
    ForeignRentalPropertyConfig,
    InflationCurve,
    PrimaryHelocConfig,
    PrimaryResidenceCaConfig,
)
from centsibility.money import HALF, ONE, TWELVE, ZERO, ensure_decimal, quantize_cents


def compute_monthly_pi_for_balance(
    *,
    balance: Decimal,
    annual_rate: Decimal,
    remaining_months: int,
) -> Decimal:
    """Exact-Decimal fixed-payment re-amortization over `remaining_months`."""
    bal = max(ZERO, ensure_decimal(balance, field_name="balance"))
    rate = max(ZERO, ensure_decimal(annual_rate, field_name="annual_rate"))
    if bal <= ZERO or remaining_months <= 0:
        return ZERO
    if rate == ZERO:
        return quantize_cents(bal / Decimal(remaining_months))
    monthly_rate = rate / TWELVE
    factor = (ONE + monthly_rate) ** remaining_months
    denom = factor - ONE
    if denom <= ZERO:
        return quantize_cents(bal / Decimal(remaining_months))
    return quantize_cents(bal * monthly_rate * factor / denom)


def compute_arm_reset_rate(
    *,
    current_rate: Decimal,
    initial_rate: Decimal,
    target_rate: Decimal,
    is_first_reset: bool,
    initial_cap: Decimal | None = None,
    periodic_cap: Decimal | None = None,
    lifetime_cap: Decimal | None = None,
    floor_rate: Decimal | None = None,
) -> Decimal:
    """Apply ARM initial, periodic, lifetime caps and floor to compute the reset annual rate."""
    cur = max(ZERO, ensure_decimal(current_rate, field_name="current_rate"))
    init_r = max(ZERO, ensure_decimal(initial_rate, field_name="initial_rate"))
    target = max(ZERO, ensure_decimal(target_rate, field_name="target_rate"))

    step_cap = initial_cap if is_first_reset else periodic_cap
    if step_cap is not None:
        cap_val = max(ZERO, ensure_decimal(step_cap, field_name="step_cap"))
        target = min(target, cur + cap_val)
        target = max(target, max(ZERO, cur - cap_val))

    if lifetime_cap is not None:
        life_val = max(ZERO, ensure_decimal(lifetime_cap, field_name="lifetime_cap"))
        target = min(target, init_r + life_val)

    if floor_rate is not None:
        floor_val = max(ZERO, ensure_decimal(floor_rate, field_name="floor_rate"))
        target = max(target, floor_val)

    return max(ZERO, target)


@dataclass(frozen=True)
class MortgageYearSummary:
    annual_pi: Decimal
    annual_interest: Decimal
    annual_principal: Decimal
    starting_balance: Decimal
    ending_balance: Decimal
    months_paid: int
    ending_rate: Decimal = ZERO
    ending_monthly_pi: Decimal = ZERO
    arm_has_reset: bool = False


def amortize_mortgage_year(
    *,
    year: int,
    starting_balance: Decimal,
    annual_rate: Decimal,
    monthly_pi: Decimal,
    payoff_date: date,
    extra_principal_paydown: Decimal = ZERO,
    arm_reset_date: date | None = None,
    arm_post_reset_rate: Decimal | None = None,
    arm_initial_rate: Decimal | None = None,
    arm_initial_cap: Decimal | None = None,
    arm_periodic_cap: Decimal | None = None,
    arm_lifetime_cap: Decimal | None = None,
    arm_floor_rate: Decimal | None = None,
    arm_reset_interval_months: int = 12,
    arm_has_reset: bool = False,
) -> MortgageYearSummary:
    """Amortize a fixed or ARM mortgage across calendar `year`, stopping at `payoff_date`."""
    bal = max(ZERO, ensure_decimal(starting_balance, field_name="starting_balance"))
    rate = max(ZERO, ensure_decimal(annual_rate, field_name="annual_rate"))
    pi = max(ZERO, ensure_decimal(monthly_pi, field_name="monthly_pi"))
    extra = max(ZERO, ensure_decimal(extra_principal_paydown, field_name="extra_principal_paydown"))
    init_rate = (
        max(ZERO, ensure_decimal(arm_initial_rate, field_name="arm_initial_rate"))
        if arm_initial_rate is not None
        else rate
    )

    if bal <= ZERO:
        return MortgageYearSummary(ZERO, ZERO, ZERO, ZERO, ZERO, 0, rate, pi, arm_has_reset)

    total_pi = ZERO
    total_int = ZERO
    total_prin = ZERO
    months_paid = 0
    interval = max(1, arm_reset_interval_months)
    did_reset = arm_has_reset

    for month in range(1, 13):
        if bal <= ZERO:
            break
        # Hard payoff date cutoff: no payments after the month of payoff_date
        if (year, month) > (payoff_date.year, payoff_date.month):
            break

        # Check ARM rate reset on exact reset month, first un-applied post-reset month,
        # or subsequent periodic adjustment months
        if arm_reset_date is not None and arm_post_reset_rate is not None:
            months_since_reset = (year - arm_reset_date.year) * 12 + (month - arm_reset_date.month)
            should_reset = (months_since_reset >= 0 and not did_reset) or (
                months_since_reset > 0 and months_since_reset % interval == 0
            )
            if should_reset:
                is_first = not did_reset
                new_rate = compute_arm_reset_rate(
                    current_rate=rate,
                    initial_rate=init_rate,
                    target_rate=arm_post_reset_rate,
                    is_first_reset=is_first,
                    initial_cap=arm_initial_cap,
                    periodic_cap=arm_periodic_cap,
                    lifetime_cap=arm_lifetime_cap,
                    floor_rate=arm_floor_rate,
                )
                did_reset = True
                rem_months = (payoff_date.year - year) * 12 + (payoff_date.month - month) + 1
                if new_rate != rate or is_first:
                    rate = new_rate
                    pi = compute_monthly_pi_for_balance(
                        balance=bal,
                        annual_rate=rate,
                        remaining_months=max(1, rem_months),
                    )

        monthly_rate = rate / TWELVE
        interest = quantize_cents(bal * monthly_rate)
        if (year, month) == (payoff_date.year, payoff_date.month):
            # Final scheduled payoff month clears remaining balance cleanly
            principal = bal
            payment = quantize_cents(principal + interest)
        else:
            sched_principal = max(ZERO, pi - interest)
            principal = min(bal, sched_principal)
            payment = quantize_cents(interest + principal)

        bal = quantize_cents(bal - principal)
        total_pi += payment
        total_int += interest
        total_prin += principal
        months_paid += 1

    if extra > ZERO and bal > ZERO:
        applied_extra = min(bal, extra)
        bal = quantize_cents(bal - applied_extra)
        total_prin = quantize_cents(total_prin + applied_extra)
        total_pi = quantize_cents(total_pi + applied_extra)

    return MortgageYearSummary(
        annual_pi=quantize_cents(total_pi),
        annual_interest=quantize_cents(total_int),
        annual_principal=quantize_cents(total_prin),
        starting_balance=quantize_cents(starting_balance),
        ending_balance=bal,
        months_paid=months_paid,
        ending_rate=rate,
        ending_monthly_pi=pi,
        arm_has_reset=did_reset,
    )


def amortize_heloc_year(
    *,
    year: int,
    starting_balance: Decimal,
    cfg: PrimaryHelocConfig,
    pay_off_in_full: bool = False,
) -> MortgageYearSummary:
    """Amortize a primary-residence HELOC across `year` (supporting draw/interest-only phase)."""
    bal = max(ZERO, ensure_decimal(starting_balance, field_name="starting_balance"))
    if not cfg.enabled or bal <= ZERO:
        return MortgageYearSummary(ZERO, ZERO, ZERO, ZERO, ZERO, 0)

    monthly_rate = max(ZERO, cfg.interest_rate_annual) / TWELVE
    total_pay = ZERO
    total_int = ZERO
    total_prin = ZERO
    months_paid = 0

    for month in range(1, 13):
        if bal <= ZERO:
            break
        if cfg.payoff_date is not None and (year, month) > (
            cfg.payoff_date.year,
            cfg.payoff_date.month,
        ):
            break

        interest = quantize_cents(bal * monthly_rate)
        is_final_month = cfg.payoff_date is not None and (year, month) == (
            cfg.payoff_date.year,
            cfg.payoff_date.month,
        )

        if is_final_month:
            principal = bal
            payment = quantize_cents(principal + interest)
        else:
            # During interest-only draw, payment covers interest plus any optional extra above it
            sched_principal = max(ZERO, cfg.monthly_payment_usd - interest)
            principal = min(bal, sched_principal)
            payment = quantize_cents(interest + principal)

        bal = quantize_cents(bal - principal)
        total_pay += payment
        total_int += interest
        total_prin += principal
        months_paid += 1

    if pay_off_in_full and bal > ZERO:
        total_prin = quantize_cents(total_prin + bal)
        total_pay = quantize_cents(total_pay + bal)
        bal = ZERO

    return MortgageYearSummary(
        annual_pi=quantize_cents(total_pay),
        annual_interest=quantize_cents(total_int),
        annual_principal=quantize_cents(total_prin),
        starting_balance=quantize_cents(starting_balance),
        ending_balance=bal,
        months_paid=months_paid,
    )


# ---------------------------------------------------------------------------
# Primary Residence (California)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PrimaryResidenceState:
    mortgage_balance_usd: Decimal
    assessed_value_usd: Decimal
    parcel_assessments_usd: Decimal
    annual_insurance_usd: Decimal
    annual_maintenance_usd: Decimal
    heloc_balance_usd: Decimal = ZERO
    mortgage_rate_annual: Decimal | None = None
    mortgage_monthly_pi_usd: Decimal | None = None
    arm_has_reset: bool = False

    @classmethod
    def from_config(cls, cfg: PrimaryResidenceCaConfig) -> PrimaryResidenceState:
        heloc_bal = (
            cfg.heloc.current_balance_usd
            if (cfg.heloc is not None and cfg.heloc.enabled)
            else ZERO
        )
        return cls(
            mortgage_balance_usd=cfg.mortgage.current_balance_usd,
            assessed_value_usd=cfg.property_tax.current_assessed_value_usd,
            parcel_assessments_usd=cfg.property_tax.fixed_parcel_assessments_usd,
            annual_insurance_usd=cfg.insurance_and_maintenance.annual_insurance_usd,
            annual_maintenance_usd=cfg.insurance_and_maintenance.annual_maintenance_usd,
            heloc_balance_usd=heloc_bal,
            mortgage_rate_annual=cfg.mortgage.interest_rate_annual,
            mortgage_monthly_pi_usd=cfg.mortgage.monthly_pi_usd,
        )


@dataclass(frozen=True)
class PrimaryResidenceYearResult:
    year: int
    mortgage_pi_usd: Decimal
    mortgage_interest_usd: Decimal
    mortgage_principal_usd: Decimal
    deductible_interest_fed_usd: Decimal
    deductible_interest_ca_usd: Decimal
    property_tax_usd: Decimal
    insurance_usd: Decimal
    maintenance_usd: Decimal
    total_housing_cash_outflow_usd: Decimal
    ending_state: PrimaryResidenceState
    heloc_payment_usd: Decimal = ZERO
    heloc_interest_usd: Decimal = ZERO
    heloc_principal_usd: Decimal = ZERO


def simulate_primary_residence_year(
    *,
    year: int,
    cfg: PrimaryResidenceCaConfig,
    state: PrimaryResidenceState,
    cpi_annual: Decimal,
    pay_off_in_full: bool = False,
) -> PrimaryResidenceYearResult:
    """Advance California primary residence one year with fixed/ARM mortgage & HELOC."""
    cpi = ensure_decimal(cpi_annual, field_name="cpi_annual")

    extra_paydown = state.mortgage_balance_usd if pay_off_in_full else ZERO
    active_rate = (
        state.mortgage_rate_annual
        if state.mortgage_rate_annual is not None
        else cfg.mortgage.interest_rate_annual
    )
    active_pi = (
        state.mortgage_monthly_pi_usd
        if state.mortgage_monthly_pi_usd is not None
        else cfg.mortgage.monthly_pi_usd
    )
    use_arm = (
        cfg.mortgage.is_arm
        and cfg.mortgage.arm_reset_date is not None
        and cfg.mortgage.arm_post_reset_rate_annual is not None
    )
    mort = amortize_mortgage_year(
        year=year,
        starting_balance=state.mortgage_balance_usd,
        annual_rate=active_rate,
        monthly_pi=active_pi,
        payoff_date=cfg.mortgage.payoff_date,
        extra_principal_paydown=extra_paydown,
        arm_reset_date=cfg.mortgage.arm_reset_date if use_arm else None,
        arm_post_reset_rate=cfg.mortgage.arm_post_reset_rate_annual if use_arm else None,
        arm_initial_rate=cfg.mortgage.interest_rate_annual if use_arm else None,
        arm_initial_cap=cfg.mortgage.arm_initial_cap if use_arm else None,
        arm_periodic_cap=cfg.mortgage.arm_periodic_cap if use_arm else None,
        arm_lifetime_cap=cfg.mortgage.arm_lifetime_cap if use_arm else None,
        arm_floor_rate=cfg.mortgage.arm_floor_rate if use_arm else None,
        arm_reset_interval_months=cfg.mortgage.arm_reset_interval_months,
        arm_has_reset=state.arm_has_reset,
    )

    if cfg.heloc is not None and cfg.heloc.enabled and state.heloc_balance_usd > ZERO:
        heloc = amortize_heloc_year(
            year=year,
            starting_balance=state.heloc_balance_usd,
            cfg=cfg.heloc,
            pay_off_in_full=pay_off_in_full,
        )
    else:
        heloc = MortgageYearSummary(ZERO, ZERO, ZERO, ZERO, ZERO, 0)

    avg_mort_bal = (mort.starting_balance + mort.ending_balance) * HALF
    avg_heloc_bal = (heloc.starting_balance + heloc.ending_balance) * HALF

    if avg_mort_bal > ZERO and mort.annual_interest > ZERO:
        fed_ratio = min(ONE, cfg.mortgage.fed_deductible_debt_cap_usd / avg_mort_bal)
        ca_ratio = min(ONE, cfg.mortgage.ca_deductible_debt_cap_usd / avg_mort_bal)
        ded_int_fed = quantize_cents(mort.annual_interest * fed_ratio)
        ded_int_ca = quantize_cents(mort.annual_interest * ca_ratio)
    else:
        ded_int_fed = ZERO
        ded_int_ca = ZERO

    # Post-TCJA: HELOC interest deductible only if used for home improvement & within remaining cap
    if (
        cfg.heloc is not None
        and cfg.heloc.used_for_home_improvement
        and avg_heloc_bal > ZERO
        and heloc.annual_interest > ZERO
    ):
        rem_fed_cap = max(ZERO, cfg.mortgage.fed_deductible_debt_cap_usd - avg_mort_bal)
        rem_ca_cap = max(ZERO, cfg.mortgage.ca_deductible_debt_cap_usd - avg_mort_bal)
        ded_int_fed = quantize_cents(
            ded_int_fed + heloc.annual_interest * min(ONE, rem_fed_cap / avg_heloc_bal)
        )
        ded_int_ca = quantize_cents(
            ded_int_ca + heloc.annual_interest * min(ONE, rem_ca_cap / avg_heloc_bal)
        )

    # Property tax: Prop 13 caps annual assessed-value growth at min(CPI, cap); 0% if cap == 0
    prop13_growth = min(max(ZERO, cpi), cfg.property_tax.prop13_annual_cap)
    ad_valorem_tax = quantize_cents(state.assessed_value_usd * cfg.property_tax.base_tax_rate)
    property_tax_usd = quantize_cents(ad_valorem_tax + state.parcel_assessments_usd)

    insurance_usd = quantize_cents(state.annual_insurance_usd)
    maintenance_usd = quantize_cents(state.annual_maintenance_usd)
    total_outflow = quantize_cents(
        mort.annual_pi + heloc.annual_pi + property_tax_usd + insurance_usd + maintenance_usd
    )

    parcel_growth = (
        ONE if cfg.property_tax.assessments_inflation_curve is InflationCurve.FIXED else (ONE + cpi)
    )
    ins_maint_growth = (
        ONE + cpi + cfg.insurance_and_maintenance.inflation_spread_over_cpi
        if cfg.insurance_and_maintenance.inflate_with_cpi
        else ONE
    )
    next_state = PrimaryResidenceState(
        mortgage_balance_usd=mort.ending_balance,
        assessed_value_usd=quantize_cents(state.assessed_value_usd * (ONE + prop13_growth)),
        parcel_assessments_usd=quantize_cents(state.parcel_assessments_usd * parcel_growth),
        annual_insurance_usd=quantize_cents(state.annual_insurance_usd * ins_maint_growth),
        annual_maintenance_usd=quantize_cents(state.annual_maintenance_usd * ins_maint_growth),
        heloc_balance_usd=heloc.ending_balance,
        mortgage_rate_annual=mort.ending_rate,
        mortgage_monthly_pi_usd=mort.ending_monthly_pi,
        arm_has_reset=mort.arm_has_reset,
    )

    return PrimaryResidenceYearResult(
        year=year,
        mortgage_pi_usd=mort.annual_pi,
        mortgage_interest_usd=mort.annual_interest,
        mortgage_principal_usd=mort.annual_principal,
        deductible_interest_fed_usd=ded_int_fed,
        deductible_interest_ca_usd=ded_int_ca,
        property_tax_usd=property_tax_usd,
        insurance_usd=insurance_usd,
        maintenance_usd=maintenance_usd,
        total_housing_cash_outflow_usd=total_outflow,
        ending_state=next_state,
        heloc_payment_usd=heloc.annual_pi,
        heloc_interest_usd=heloc.annual_interest,
        heloc_principal_usd=heloc.annual_principal,
    )


# ---------------------------------------------------------------------------
# Out-of-Country Rental Property (Dual ADS, PAL, FTC, IRC Section 988)
# ---------------------------------------------------------------------------


def compute_ads_depreciation_year(
    *,
    tax_year: int,
    placed_in_service_date: date,
    depreciable_basis_usd: Decimal,
    recovery_years: int,
) -> Decimal:
    """Straight-line ADS residential rental depreciation with IRS mid-month convention."""
    basis = max(ZERO, ensure_decimal(depreciable_basis_usd, field_name="depreciable_basis_usd"))
    if basis <= ZERO or recovery_years <= 0:
        return ZERO

    start_year = placed_in_service_date.year
    end_year = start_year + recovery_years  # Mid-month spills into year (start + N)
    if tax_year < start_year or tax_year > end_year:
        return ZERO

    annual_full = basis / Decimal(recovery_years)
    start_month = Decimal(placed_in_service_date.month)

    if tax_year == start_year:
        first_year_fraction = (Decimal("12.5") - start_month) / TWELVE
        return quantize_cents(annual_full * first_year_fraction)
    if tax_year == end_year:
        final_year_fraction = (start_month - HALF) / TWELVE
        return quantize_cents(annual_full * final_year_fraction)
    return quantize_cents(annual_full)


def compute_sec988_mortgage_fx_gain_loss(
    *,
    principal_paid_native: Decimal,
    origination_fx_usd_per_native: Decimal,
    payment_fx_usd_per_native: Decimal,
) -> Decimal:
    """IRC §988 ordinary FX gain/loss on repaying a foreign-currency denominated mortgage.

    Formula: Principal_Native * (Origination_FX - Payment_FX).
    - Positive => Ordinary FX GAIN (foreign currency weakened; repaid debt with fewer USD).
    - Negative => Ordinary FX LOSS (foreign currency strengthened; repaid debt with more USD).
    """
    prin = max(ZERO, ensure_decimal(principal_paid_native, field_name="principal_paid_native"))
    orig_fx = ensure_decimal(origination_fx_usd_per_native, field_name="origination_fx")
    pay_fx = ensure_decimal(payment_fx_usd_per_native, field_name="payment_fx")
    if orig_fx <= ZERO or pay_fx <= ZERO:
        raise ValueError("FX rates must be strictly positive")
    return quantize_cents(prin * (orig_fx - pay_fx))


PAL_ACTIVE_ALLOWANCE_MAX = Decimal("25000.00")
PAL_PHASEOUT_START_MAGI = Decimal("100000.00")
PAL_PHASEOUT_RATE = Decimal("0.50")


def compute_pal_active_participation_allowance(
    *,
    modified_agi_usd: Decimal,
    is_mfs: bool = False,
) -> Decimal:
    """IRC §469(i) $25,000 active-participation rental real estate loss allowance.

    Applies to both domestic and foreign rental properties; California conforms via FTB 3801.
    Phases out at 50 cents per dollar of MAGI between $100,000 and $150,000 ($0 for MFS living
    together).
    """
    if is_mfs:
        return ZERO
    magi = max(ZERO, quantize_cents(ensure_decimal(modified_agi_usd, field_name="modified_agi")))
    excess = max(ZERO, quantize_cents(magi - PAL_PHASEOUT_START_MAGI))
    reduction = quantize_cents(excess * PAL_PHASEOUT_RATE)
    return max(ZERO, quantize_cents(PAL_ACTIVE_ALLOWANCE_MAX - reduction))


def _apply_passive_loss_rules(
    *,
    pre_pal_net_income_usd: Decimal,
    prior_suspended_pal_usd: Decimal,
    is_disposition: bool,
    active_allowance_usd: Decimal = ZERO,
) -> tuple[Decimal, Decimal, Decimal]:
    """Form 8582 / FTB 3801 passive activity loss carryforward + §469(i) active allowance rules.

    Returns (reportable_schedule_e_usd, new_suspended_pal_usd, pal_released_usd).
    """
    pre = quantize_cents(pre_pal_net_income_usd)
    suspended = max(ZERO, quantize_cents(prior_suspended_pal_usd))
    allowance = max(ZERO, quantize_cents(active_allowance_usd))

    if is_disposition:
        # Complete taxable disposition releases all suspended passive losses
        reportable = quantize_cents(pre - suspended)
        return reportable, ZERO, suspended

    if pre < ZERO:
        loss_abs = abs(pre)
        allowed_loss = min(loss_abs, allowance)
        newly_suspended = quantize_cents(loss_abs - allowed_loss)
        new_suspended = quantize_cents(suspended + newly_suspended)
        return quantize_cents(-allowed_loss), new_suspended, ZERO

    # Positive passive income absorbs prior suspended PAL first
    released = min(pre, suspended)
    reportable = quantize_cents(pre - released)
    new_suspended = quantize_cents(suspended - released)
    return reportable, new_suspended, released


def apply_aggregate_passive_loss_rules(
    *,
    pre_pal_net_incomes_usd: list[Decimal] | tuple[Decimal, ...],
    prior_suspended_pal_usd: Decimal,
    modified_agi_ex_pal_usd: Decimal,
    is_mfs: bool = False,
    active_participation: bool = True,
) -> tuple[Decimal, Decimal, Decimal]:
    """Aggregate Form 8582 / FTB 3801 PAL netting across ALL passive rental activities.

    Netting passive gains and losses across properties happens before applying the IRC §469(i)
    $25k active-participation allowance ($100k–$150k MAGI phase-out) and suspended carryforwards.
    Returns (reportable_schedule_e_usd, new_suspended_pal_usd, pal_released_usd).
    """
    aggregate_pre = quantize_cents(sum(pre_pal_net_incomes_usd, ZERO))
    allowance = (
        compute_pal_active_participation_allowance(
            modified_agi_usd=modified_agi_ex_pal_usd,
            is_mfs=is_mfs,
        )
        if active_participation
        else ZERO
    )
    return _apply_passive_loss_rules(
        pre_pal_net_income_usd=aggregate_pre,
        prior_suspended_pal_usd=prior_suspended_pal_usd,
        is_disposition=False,
        active_allowance_usd=allowance,
    )


@dataclass(frozen=True)
class ForeignRentalState:
    mortgage_balance_native: Decimal
    monthly_gross_rent_native: Decimal
    annual_opex_native: Decimal
    federal_pal_suspended_usd: Decimal
    california_pal_suspended_usd: Decimal
    accumulated_depr_fed_usd: Decimal
    accumulated_depr_ca_usd: Decimal

    @classmethod
    def from_config(cls, cfg: ForeignRentalPropertyConfig) -> ForeignRentalState:
        return cls(
            mortgage_balance_native=cfg.mortgage.current_balance_native,
            monthly_gross_rent_native=cfg.operations.monthly_gross_rent_native,
            annual_opex_native=cfg.operations.annual_opex_native,
            federal_pal_suspended_usd=cfg.carryforwards_initial.federal_pal_suspended_usd,
            california_pal_suspended_usd=cfg.carryforwards_initial.california_pal_suspended_usd,
            accumulated_depr_fed_usd=ZERO,
            accumulated_depr_ca_usd=ZERO,
        )


@dataclass(frozen=True)
class ForeignRentalYearResult:
    year: int
    fx_usd_per_native: Decimal

    # Native currency cash flow
    effective_rent_native: Decimal
    mortgage_pi_native: Decimal
    mortgage_interest_native: Decimal
    mortgage_principal_native: Decimal
    opex_native: Decimal
    foreign_income_tax_native: Decimal
    net_cash_flow_native: Decimal

    # USD cash flow & tax reporting
    net_cash_flow_usd: Decimal
    foreign_income_tax_usd: Decimal
    ads_depreciation_fed_usd: Decimal
    ads_depreciation_ca_usd: Decimal
    schedule_e_pre_pal_fed_usd: Decimal
    schedule_e_pre_pal_ca_usd: Decimal
    schedule_e_reportable_fed_usd: Decimal
    schedule_e_reportable_ca_usd: Decimal
    pal_released_fed_usd: Decimal
    pal_released_ca_usd: Decimal

    # IRC Section 988 FX gain/loss on mortgage principal paydown
    sec988_fx_gain_loss_usd: Decimal
    sec988_warnings: tuple[str, ...]

    ending_state: ForeignRentalState


def building_depreciable_basis_usd(cfg: ForeignRentalPropertyConfig) -> Decimal:
    """Compute initial building-only USD depreciable basis (excluding land)."""
    total_cost_native = cfg.purchase_price_native + cfg.closing_costs_capitalized_native
    building_native = total_cost_native * (ONE - cfg.land_value_pct)
    return quantize_cents(building_native * cfg.acquisition_fx_usd_per_native)


def simulate_foreign_rental_year(
    *,
    year: int,
    cfg: ForeignRentalPropertyConfig,
    state: ForeignRentalState,
    fx_usd_per_native: Decimal,
    extra_principal_paydown_native: Decimal = ZERO,
    is_refinance_or_payoff: bool = False,
    is_disposition: bool = False,
) -> ForeignRentalYearResult:
    """Simulate one year of an out-of-country rental property (cash flow + dual US/CA taxes)."""
    fx = ensure_decimal(fx_usd_per_native, field_name="fx_usd_per_native")
    if fx <= ZERO:
        raise ValueError(f"FX rate must be positive, got {fx}")

    effective_rent_native = quantize_cents(
        state.monthly_gross_rent_native * TWELVE * (ONE - cfg.operations.vacancy_rate)
    )
    opex_native = quantize_cents(state.annual_opex_native)

    extra_paydown = (
        state.mortgage_balance_native
        if (is_disposition or is_refinance_or_payoff) and extra_principal_paydown_native == ZERO
        else ensure_decimal(extra_principal_paydown_native)
    )

    mort = amortize_mortgage_year(
        year=year,
        starting_balance=state.mortgage_balance_native,
        annual_rate=cfg.mortgage.interest_rate_annual,
        monthly_pi=cfg.mortgage.monthly_pi_native,
        payoff_date=cfg.mortgage.payoff_date,
        extra_principal_paydown=extra_paydown,
    )

    # Local foreign taxable net income (Rent - Interest - OpEx) drives foreign tax paid
    foreign_tax_base_native = max(
        ZERO, effective_rent_native - mort.annual_interest - opex_native
    )
    foreign_tax_native = quantize_cents(
        foreign_tax_base_native * cfg.operations.foreign_income_tax_effective_rate
    )

    # Cash flow deducts full P&I + OpEx + Foreign Tax (never depreciation)
    net_cash_flow_native = quantize_cents(
        effective_rent_native - mort.annual_pi - opex_native - foreign_tax_native
    )
    net_cash_flow_usd = quantize_cents(net_cash_flow_native * fx)
    foreign_tax_usd = quantize_cents(foreign_tax_native * fx)

    # Dual straight-line ADS depreciation (building only + capital improvements)
    base_building_usd = building_depreciable_basis_usd(cfg)
    depr_fed = compute_ads_depreciation_year(
        tax_year=year,
        placed_in_service_date=cfg.placed_in_service_date,
        depreciable_basis_usd=base_building_usd,
        recovery_years=cfg.depreciation_years_federal,
    )
    depr_ca = compute_ads_depreciation_year(
        tax_year=year,
        placed_in_service_date=cfg.placed_in_service_date,
        depreciable_basis_usd=base_building_usd,
        recovery_years=cfg.depreciation_years_california,
    )
    for imp in cfg.capital_improvements:
        imp_basis_usd = quantize_cents(imp.amount_native * imp.fx_usd_per_native)
        depr_fed += compute_ads_depreciation_year(
            tax_year=year,
            placed_in_service_date=imp.date,
            depreciable_basis_usd=imp_basis_usd,
            recovery_years=cfg.depreciation_years_federal,
        )
        depr_ca += compute_ads_depreciation_year(
            tax_year=year,
            placed_in_service_date=imp.date,
            depreciable_basis_usd=imp_basis_usd,
            recovery_years=cfg.depreciation_years_california,
        )
    depr_fed = quantize_cents(depr_fed)
    depr_ca = quantize_cents(depr_ca)

    # Schedule E taxable income (Rent - Interest only - OpEx) * FX - ADS Depreciation
    noi_after_interest_usd = quantize_cents(
        (effective_rent_native - mort.annual_interest - opex_native) * fx
    )
    sched_e_pre_fed = quantize_cents(noi_after_interest_usd - depr_fed)
    sched_e_pre_ca = quantize_cents(noi_after_interest_usd - depr_ca)

    sched_e_fed, new_pal_fed, released_fed = _apply_passive_loss_rules(
        pre_pal_net_income_usd=sched_e_pre_fed,
        prior_suspended_pal_usd=state.federal_pal_suspended_usd,
        is_disposition=is_disposition,
    )
    sched_e_ca, new_pal_ca, released_ca = _apply_passive_loss_rules(
        pre_pal_net_income_usd=sched_e_pre_ca,
        prior_suspended_pal_usd=state.california_pal_suspended_usd,
        is_disposition=is_disposition,
    )

    # IRC Section 988 ordinary FX gain/loss on mortgage principal repaid this year
    sec988_usd = compute_sec988_mortgage_fx_gain_loss(
        principal_paid_native=mort.annual_principal,
        origination_fx_usd_per_native=cfg.mortgage.origination_fx_usd_per_native,
        payment_fx_usd_per_native=fx,
    )
    prop_label = cfg.name.strip() if cfg.name.strip() else cfg.id
    warnings: list[str] = []
    if is_refinance_or_payoff or is_disposition:
        event_kind = "sale/disposition" if is_disposition else "refinance/payoff"
        warnings.append(
            f"IRC §988 {event_kind} event on {prop_label}: ordinary FX "
            f"{'gain' if sec988_usd >= ZERO else 'loss'} of ${abs(sec988_usd):,.2f} "
            f"(origination FX {cfg.mortgage.origination_fx_usd_per_native} vs {fx})."
        )
    elif abs(sec988_usd) >= cfg.mortgage.sec988_warning_threshold_usd:
        warnings.append(
            f"IRC §988 mortgage principal paydown on {prop_label}: ordinary FX "
            f"{'gain' if sec988_usd >= ZERO else 'loss'} of ${abs(sec988_usd):,.2f} "
            f"exceeds ${cfg.mortgage.sec988_warning_threshold_usd:,.2f} warning threshold."
        )

    next_state = ForeignRentalState(
        mortgage_balance_native=mort.ending_balance,
        monthly_gross_rent_native=quantize_cents(
            state.monthly_gross_rent_native * (ONE + cfg.operations.rent_inflation_native)
        ),
        annual_opex_native=quantize_cents(
            state.annual_opex_native * (ONE + cfg.operations.opex_inflation_native)
        ),
        federal_pal_suspended_usd=new_pal_fed,
        california_pal_suspended_usd=new_pal_ca,
        accumulated_depr_fed_usd=quantize_cents(state.accumulated_depr_fed_usd + depr_fed),
        accumulated_depr_ca_usd=quantize_cents(state.accumulated_depr_ca_usd + depr_ca),
    )

    return ForeignRentalYearResult(
        year=year,
        fx_usd_per_native=fx,
        effective_rent_native=effective_rent_native,
        mortgage_pi_native=mort.annual_pi,
        mortgage_interest_native=mort.annual_interest,
        mortgage_principal_native=mort.annual_principal,
        opex_native=opex_native,
        foreign_income_tax_native=foreign_tax_native,
        net_cash_flow_native=net_cash_flow_native,
        net_cash_flow_usd=net_cash_flow_usd,
        foreign_income_tax_usd=foreign_tax_usd,
        ads_depreciation_fed_usd=depr_fed,
        ads_depreciation_ca_usd=depr_ca,
        schedule_e_pre_pal_fed_usd=sched_e_pre_fed,
        schedule_e_pre_pal_ca_usd=sched_e_pre_ca,
        schedule_e_reportable_fed_usd=sched_e_fed,
        schedule_e_reportable_ca_usd=sched_e_ca,
        pal_released_fed_usd=released_fed,
        pal_released_ca_usd=released_ca,
        sec988_fx_gain_loss_usd=sec988_usd,
        sec988_warnings=tuple(warnings),
        ending_state=next_state,
    )


# ---------------------------------------------------------------------------
# Current-Year Modeled Monthly Housing Spend Breakdown (Primary / HELOC / Rentals)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PrimaryHousingMonthlyBreakdown:
    """Modeled monthly & annual housing spend for the primary residence (excluding HELOC)."""

    enabled: bool
    mortgage_pi_monthly_usd: Decimal = ZERO
    mortgage_pi_annual_usd: Decimal = ZERO
    property_tax_monthly_usd: Decimal = ZERO
    property_tax_annual_usd: Decimal = ZERO
    insurance_monthly_usd: Decimal = ZERO
    insurance_annual_usd: Decimal = ZERO
    maintenance_monthly_usd: Decimal = ZERO
    maintenance_annual_usd: Decimal = ZERO
    total_monthly_usd: Decimal = ZERO
    total_annual_usd: Decimal = ZERO
    mortgage_balance_usd: Decimal = ZERO
    mortgage_payoff_date: date | None = None
    is_arm: bool = False
    arm_reset_date: date | None = None
    arm_post_reset_rate_annual: Decimal | None = None
    arm_est_post_reset_pi_monthly_usd: Decimal | None = None


@dataclass(frozen=True)
class HelocMonthlyBreakdown:
    """Modeled monthly & annual debt service for a HELOC on the primary residence."""

    enabled: bool
    current_balance_usd: Decimal = ZERO
    credit_limit_usd: Decimal = ZERO
    interest_rate_annual: Decimal = ZERO
    monthly_interest_usd: Decimal = ZERO
    monthly_principal_usd: Decimal = ZERO
    total_monthly_usd: Decimal = ZERO
    total_annual_usd: Decimal = ZERO
    interest_only_until_date: date | None = None
    payoff_date: date | None = None


@dataclass(frozen=True)
class RentalPropertyMonthlyBreakdown:
    """Modeled monthly & annual expenses, rent, and net cash flow for one rental property."""

    property_id: str
    name: str
    country_code: str
    native_currency: str
    spot_fx_usd_per_native: Decimal
    mortgage_pi_monthly_usd: Decimal
    mortgage_pi_annual_usd: Decimal
    opex_monthly_usd: Decimal
    opex_annual_usd: Decimal
    foreign_tax_monthly_usd: Decimal
    foreign_tax_annual_usd: Decimal
    gross_outflow_monthly_usd: Decimal
    gross_outflow_annual_usd: Decimal
    effective_rent_monthly_usd: Decimal
    effective_rent_annual_usd: Decimal
    net_cash_flow_monthly_usd: Decimal
    net_cash_flow_annual_usd: Decimal
    net_out_of_pocket_monthly_usd: Decimal
    net_out_of_pocket_annual_usd: Decimal


@dataclass(frozen=True)
class MonthlyHousingSummary:
    """Complete modeled monthly housing spend broken down by Primary, HELOC, and Rentals."""

    primary: PrimaryHousingMonthlyBreakdown
    heloc: HelocMonthlyBreakdown
    rentals: tuple[RentalPropertyMonthlyBreakdown, ...]
    primary_monthly_usd: Decimal
    primary_annual_usd: Decimal
    heloc_monthly_usd: Decimal
    heloc_annual_usd: Decimal
    rental_gross_outflow_monthly_usd: Decimal
    rental_gross_outflow_annual_usd: Decimal
    rental_effective_rent_monthly_usd: Decimal
    rental_effective_rent_annual_usd: Decimal
    rental_net_cash_flow_monthly_usd: Decimal
    rental_net_cash_flow_annual_usd: Decimal
    rental_net_out_of_pocket_monthly_usd: Decimal
    rental_net_out_of_pocket_annual_usd: Decimal
    gross_housing_outflow_monthly_usd: Decimal
    gross_housing_outflow_annual_usd: Decimal
    net_housing_monthly_usd: Decimal
    net_housing_annual_usd: Decimal

    @property
    def has_any_housing(self) -> bool:
        return self.primary.enabled or self.heloc.enabled or bool(self.rentals)


@dataclass(frozen=True)
class HomeSaleEconomics:
    """Exact-Decimal primary residence sale proceeds and IRC §121 taxable gain."""

    gross_sale_price_usd: Decimal
    selling_costs_usd: Decimal
    debt_payoff_usd: Decimal
    net_sale_proceeds_usd: Decimal
    realized_gain_usd: Decimal
    sec121_exclusion_usd: Decimal
    taxable_ltcg_usd: Decimal


def compute_home_sale_economics(
    *,
    gross_sale_price_usd: Decimal,
    selling_cost_pct: Decimal,
    mortgage_balance_usd: Decimal,
    heloc_balance_usd: Decimal,
    purchase_price_usd: Decimal,
    capital_improvements_usd: Decimal,
    filing_status: FilingStatus,
) -> HomeSaleEconomics:
    """Compute primary-home sale cash proceeds and IRC §121 exclusion ($500k MFJ / $250k other)."""
    gross = max(ZERO, quantize_cents(gross_sale_price_usd))
    selling_costs = quantize_cents(gross * max(ZERO, selling_cost_pct))
    debt_payoff = quantize_cents(max(ZERO, mortgage_balance_usd) + max(ZERO, heloc_balance_usd))
    net_proceeds = quantize_cents(max(ZERO, gross - selling_costs - debt_payoff))
    basis = quantize_cents(max(ZERO, purchase_price_usd) + max(ZERO, capital_improvements_usd))
    realized_gain = quantize_cents(max(ZERO, gross - selling_costs - basis))
    exclusion = Decimal("500000.00") if filing_status is FilingStatus.MFJ else Decimal("250000.00")
    taxable_ltcg = quantize_cents(max(ZERO, realized_gain - exclusion))
    return HomeSaleEconomics(
        gross_sale_price_usd=gross,
        selling_costs_usd=selling_costs,
        debt_payoff_usd=debt_payoff,
        net_sale_proceeds_usd=net_proceeds,
        realized_gain_usd=realized_gain,
        sec121_exclusion_usd=exclusion,
        taxable_ltcg_usd=taxable_ltcg,
    )


def compute_monthly_housing_summary(
    primary_residence_ca: PrimaryResidenceCaConfig | None,
    foreign_rental_properties: list[ForeignRentalPropertyConfig] | tuple[
        ForeignRentalPropertyConfig, ...
    ] = (),
    *,
    as_of: date | None = None,
) -> MonthlyHousingSummary:
    """Compute exact-Decimal modeled monthly & annual housing spend across all properties.

    Matches the simulation engine's treatment:
    - Primary residence: Mortgage P&I (when balance > 0), Prop 13 tax + parcel assessments,
      home insurance, and home maintenance.
    - HELOC: Interest + scheduled principal payment (when enabled and balance > 0; during
      interest-only draw with $0 entered payment, models accrued monthly interest).
    - Rental properties: Mortgage P&I + OpEx + estimated foreign income tax at spot FX,
      alongside effective rent (net of vacancy) and net cash flow. Positive aggregate rental
      cash flow is a cash inflow; negative aggregate rental cash flow adds to out-of-pocket
      housing spend (`net_housing_monthly_usd`), matching `withdrawal_solver.py`.
    """
    # 1. Primary Residence (excluding HELOC)
    if primary_residence_ca is not None and primary_residence_ca.enabled:
        home = primary_residence_ca
        mort_pi_mo = (
            quantize_cents(home.mortgage.monthly_pi_usd)
            if home.mortgage.current_balance_usd > ZERO
            else ZERO
        )
        mort_pi_yr = quantize_cents(mort_pi_mo * TWELVE)

        prop_tax_yr = quantize_cents(
            quantize_cents(
                home.property_tax.current_assessed_value_usd * home.property_tax.base_tax_rate
            )
            + home.property_tax.fixed_parcel_assessments_usd
        )
        prop_tax_mo = quantize_cents(prop_tax_yr / TWELVE)

        ins_yr = quantize_cents(home.insurance_and_maintenance.annual_insurance_usd)
        ins_mo = quantize_cents(ins_yr / TWELVE)

        maint_yr = quantize_cents(home.insurance_and_maintenance.annual_maintenance_usd)
        maint_mo = quantize_cents(maint_yr / TWELVE)

        primary_mo = quantize_cents(mort_pi_mo + prop_tax_mo + ins_mo + maint_mo)
        primary_yr = quantize_cents(mort_pi_yr + prop_tax_yr + ins_yr + maint_yr)

        arm_est_pi: Decimal | None = None
        arm_post_rate: Decimal | None = None
        if (
            home.mortgage.is_arm
            and home.mortgage.arm_reset_date is not None
            and home.mortgage.arm_post_reset_rate_annual is not None
            and home.mortgage.current_balance_usd > ZERO
        ):
            arm_post_rate = compute_arm_reset_rate(
                current_rate=home.mortgage.interest_rate_annual,
                initial_rate=home.mortgage.interest_rate_annual,
                target_rate=home.mortgage.arm_post_reset_rate_annual,
                is_first_reset=True,
                initial_cap=home.mortgage.arm_initial_cap,
                periodic_cap=home.mortgage.arm_periodic_cap,
                lifetime_cap=home.mortgage.arm_lifetime_cap,
                floor_rate=home.mortgage.arm_floor_rate,
            )
            rem_months = (
                (home.mortgage.payoff_date.year - home.mortgage.arm_reset_date.year) * 12
                + (home.mortgage.payoff_date.month - home.mortgage.arm_reset_date.month)
                + 1
            )
            # Project balance forward from as_of to arm_reset_date at current rate & P&I
            today = as_of or date.today()
            months_until_reset = max(
                0,
                (home.mortgage.arm_reset_date.year - today.year) * 12
                + (home.mortgage.arm_reset_date.month - today.month),
            )
            proj_bal = home.mortgage.current_balance_usd
            cur_mo_rate = home.mortgage.interest_rate_annual / TWELVE
            cur_pi = home.mortgage.monthly_pi_usd
            for _ in range(months_until_reset):
                if proj_bal <= ZERO:
                    break
                mo_int = quantize_cents(proj_bal * cur_mo_rate)
                mo_prin = min(proj_bal, max(ZERO, quantize_cents(cur_pi - mo_int)))
                proj_bal = quantize_cents(proj_bal - mo_prin)
            arm_est_pi = compute_monthly_pi_for_balance(
                balance=proj_bal,
                annual_rate=arm_post_rate,
                remaining_months=max(1, rem_months),
            )

        primary = PrimaryHousingMonthlyBreakdown(
            enabled=True,
            mortgage_pi_monthly_usd=mort_pi_mo,
            mortgage_pi_annual_usd=mort_pi_yr,
            property_tax_monthly_usd=prop_tax_mo,
            property_tax_annual_usd=prop_tax_yr,
            insurance_monthly_usd=ins_mo,
            insurance_annual_usd=ins_yr,
            maintenance_monthly_usd=maint_mo,
            maintenance_annual_usd=maint_yr,
            total_monthly_usd=primary_mo,
            total_annual_usd=primary_yr,
            mortgage_balance_usd=quantize_cents(home.mortgage.current_balance_usd),
            mortgage_payoff_date=home.mortgage.payoff_date,
            is_arm=home.mortgage.is_arm,
            arm_reset_date=home.mortgage.arm_reset_date,
            arm_post_reset_rate_annual=arm_post_rate,
            arm_est_post_reset_pi_monthly_usd=arm_est_pi,
        )
    else:
        primary = PrimaryHousingMonthlyBreakdown(enabled=False)

    # 2. HELOC on Primary Residence
    heloc_cfg = (
        primary_residence_ca.heloc
        if (primary_residence_ca is not None and primary_residence_ca.enabled)
        else None
    )
    if heloc_cfg is not None and heloc_cfg.enabled:
        bal = quantize_cents(max(ZERO, heloc_cfg.current_balance_usd))
        if bal > ZERO:
            mo_int = quantize_cents(bal * (max(ZERO, heloc_cfg.interest_rate_annual) / TWELVE))
            mo_prin = min(bal, max(ZERO, quantize_cents(heloc_cfg.monthly_payment_usd - mo_int)))
            heloc_mo = quantize_cents(mo_int + mo_prin)
            heloc_yr = quantize_cents(heloc_mo * TWELVE)
        else:
            mo_int = ZERO
            mo_prin = ZERO
            heloc_mo = ZERO
            heloc_yr = ZERO

        heloc = HelocMonthlyBreakdown(
            enabled=True,
            current_balance_usd=bal,
            credit_limit_usd=quantize_cents(heloc_cfg.credit_limit_usd),
            interest_rate_annual=heloc_cfg.interest_rate_annual,
            monthly_interest_usd=mo_int,
            monthly_principal_usd=mo_prin,
            total_monthly_usd=heloc_mo,
            total_annual_usd=heloc_yr,
            interest_only_until_date=heloc_cfg.interest_only_until_date,
            payoff_date=heloc_cfg.payoff_date,
        )
    else:
        heloc = HelocMonthlyBreakdown(enabled=False)

    # 3. Foreign Rental Properties (converted to USD at spot FX)
    rental_items: list[RentalPropertyMonthlyBreakdown] = []
    for r in foreign_rental_properties:
        fx = r.fx_assumptions.spot_usd_per_native

        if r.mortgage.current_balance_native > ZERO:
            r_mort_mo_usd = quantize_cents(r.mortgage.monthly_pi_native * fx)
            r_mort_yr_usd = quantize_cents(r.mortgage.monthly_pi_native * TWELVE * fx)
            r_int_yr_native = quantize_cents(
                r.mortgage.current_balance_native * max(ZERO, r.mortgage.interest_rate_annual)
            )
        else:
            r_mort_mo_usd = ZERO
            r_mort_yr_usd = ZERO
            r_int_yr_native = ZERO

        r_opex_yr_native = quantize_cents(r.operations.annual_opex_native)
        r_opex_yr_usd = quantize_cents(r_opex_yr_native * fx)
        r_opex_mo_usd = quantize_cents(r_opex_yr_usd / TWELVE)

        r_eff_rent_yr_native = quantize_cents(
            r.operations.monthly_gross_rent_native * TWELVE * (ONE - r.operations.vacancy_rate)
        )
        r_eff_rent_yr_usd = quantize_cents(r_eff_rent_yr_native * fx)
        r_eff_rent_mo_usd = quantize_cents(r_eff_rent_yr_usd / TWELVE)

        r_tax_base_yr_native = max(ZERO, r_eff_rent_yr_native - r_int_yr_native - r_opex_yr_native)
        r_ftax_yr_native = quantize_cents(
            r_tax_base_yr_native * r.operations.foreign_income_tax_effective_rate
        )
        r_ftax_yr_usd = quantize_cents(r_ftax_yr_native * fx)
        r_ftax_mo_usd = quantize_cents(r_ftax_yr_usd / TWELVE)

        r_gross_mo = quantize_cents(r_mort_mo_usd + r_opex_mo_usd + r_ftax_mo_usd)
        r_gross_yr = quantize_cents(r_mort_yr_usd + r_opex_yr_usd + r_ftax_yr_usd)
        r_net_cf_mo = quantize_cents(r_eff_rent_mo_usd - r_gross_mo)
        r_net_cf_yr = quantize_cents(r_eff_rent_yr_usd - r_gross_yr)
        r_oop_mo = max(ZERO, -r_net_cf_mo)
        r_oop_yr = max(ZERO, -r_net_cf_yr)

        rental_items.append(
            RentalPropertyMonthlyBreakdown(
                property_id=r.id,
                name=r.name,
                country_code=r.country_code,
                native_currency=r.native_currency,
                spot_fx_usd_per_native=fx,
                mortgage_pi_monthly_usd=r_mort_mo_usd,
                mortgage_pi_annual_usd=r_mort_yr_usd,
                opex_monthly_usd=r_opex_mo_usd,
                opex_annual_usd=r_opex_yr_usd,
                foreign_tax_monthly_usd=r_ftax_mo_usd,
                foreign_tax_annual_usd=r_ftax_yr_usd,
                gross_outflow_monthly_usd=r_gross_mo,
                gross_outflow_annual_usd=r_gross_yr,
                effective_rent_monthly_usd=r_eff_rent_mo_usd,
                effective_rent_annual_usd=r_eff_rent_yr_usd,
                net_cash_flow_monthly_usd=r_net_cf_mo,
                net_cash_flow_annual_usd=r_net_cf_yr,
                net_out_of_pocket_monthly_usd=r_oop_mo,
                net_out_of_pocket_annual_usd=r_oop_yr,
            )
        )

    rental_gross_mo = quantize_cents(sum((r.gross_outflow_monthly_usd for r in rental_items), ZERO))
    rental_gross_yr = quantize_cents(sum((r.gross_outflow_annual_usd for r in rental_items), ZERO))
    rental_rent_mo = quantize_cents(sum((r.effective_rent_monthly_usd for r in rental_items), ZERO))
    rental_rent_yr = quantize_cents(sum((r.effective_rent_annual_usd for r in rental_items), ZERO))
    rental_net_cf_mo = quantize_cents(
        sum((r.net_cash_flow_monthly_usd for r in rental_items), ZERO)
    )
    rental_net_cf_yr = quantize_cents(
        sum((r.net_cash_flow_annual_usd for r in rental_items), ZERO)
    )
    rental_oop_mo = max(ZERO, -rental_net_cf_mo)
    rental_oop_yr = max(ZERO, -rental_net_cf_yr)

    gross_all_mo = quantize_cents(
        primary.total_monthly_usd + heloc.total_monthly_usd + rental_gross_mo
    )
    gross_all_yr = quantize_cents(
        primary.total_annual_usd + heloc.total_annual_usd + rental_gross_yr
    )
    net_housing_mo = quantize_cents(
        primary.total_monthly_usd + heloc.total_monthly_usd + rental_oop_mo
    )
    net_housing_yr = quantize_cents(
        primary.total_annual_usd + heloc.total_annual_usd + rental_oop_yr
    )

    return MonthlyHousingSummary(
        primary=primary,
        heloc=heloc,
        rentals=tuple(rental_items),
        primary_monthly_usd=primary.total_monthly_usd,
        primary_annual_usd=primary.total_annual_usd,
        heloc_monthly_usd=heloc.total_monthly_usd,
        heloc_annual_usd=heloc.total_annual_usd,
        rental_gross_outflow_monthly_usd=rental_gross_mo,
        rental_gross_outflow_annual_usd=rental_gross_yr,
        rental_effective_rent_monthly_usd=rental_rent_mo,
        rental_effective_rent_annual_usd=rental_rent_yr,
        rental_net_cash_flow_monthly_usd=rental_net_cf_mo,
        rental_net_cash_flow_annual_usd=rental_net_cf_yr,
        rental_net_out_of_pocket_monthly_usd=rental_oop_mo,
        rental_net_out_of_pocket_annual_usd=rental_oop_yr,
        gross_housing_outflow_monthly_usd=gross_all_mo,
        gross_housing_outflow_annual_usd=gross_all_yr,
        net_housing_monthly_usd=net_housing_mo,
        net_housing_annual_usd=net_housing_yr,
    )
