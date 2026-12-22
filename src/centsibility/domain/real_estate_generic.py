"""Generic multi-property, multi-loan real estate projection engine.

Supports any combination of:
- Multiple primary residences, second/vacation homes, US domestic rentals (MACRS 27.5-yr),
  foreign rentals (ADS 30/40-yr + Section 988 FX + Form 1116 FTC), and land.
- Multiple loans per property (fixed mortgages, ARMs, HELOCs, 2nd mortgages).
- Configurable state property-tax assessment caps (e.g., CA Prop 13 2%, FL 3%, or uncapped).
- Planned property sales with IRC §121 ($250k/$500k) exclusion for primary residences.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal

from centsibility.config import (
    FilingStatus,
    LoanType,
    PrimaryHelocConfig,
    PropertyLoanConfig,
    PropertyType,
    RealEstatePropertyConfig,
)
from centsibility.domain.real_estate import (
    amortize_heloc_year,
    amortize_mortgage_year,
    compute_sec988_mortgage_fx_gain_loss,
)
from centsibility.money import ONE, TWELVE, ZERO, ensure_decimal, quantize_cents


@dataclass
class LoanRuntimeState:
    loan_id: str
    balance: Decimal
    rate: Decimal
    monthly_payment: Decimal
    arm_has_reset: bool = False


@dataclass
class PropertyRuntimeState:
    property_id: str
    market_value_native: Decimal
    assessed_value_usd: Decimal
    parcel_assessments_usd: Decimal
    annual_insurance_usd: Decimal
    annual_maintenance_usd: Decimal
    monthly_gross_rent_native: Decimal
    annual_opex_native: Decimal
    fed_pal_suspended_usd: Decimal
    state_pal_suspended_usd: Decimal
    fx_usd_per_native: Decimal
    sold: bool = False
    loans: dict[str, LoanRuntimeState] = field(default_factory=dict)


@dataclass(frozen=True)
class GenericRealEstateYearAggregate:
    """Annual aggregate across all generic `properties` for the withdrawal solver & ledger."""

    personal_housing_outflow_usd: Decimal = ZERO
    rental_net_cash_flow_usd: Decimal = ZERO
    deductible_mortgage_interest_fed_usd: Decimal = ZERO
    deductible_mortgage_interest_state_usd: Decimal = ZERO
    personal_property_tax_usd: Decimal = ZERO
    schedule_e_net_fed_usd: Decimal = ZERO
    schedule_e_net_state_usd: Decimal = ZERO
    foreign_taxable_income_usd: Decimal = ZERO
    foreign_income_tax_paid_usd: Decimal = ZERO
    sec988_ordinary_fx_usd: Decimal = ZERO
    sale_net_proceeds_usd: Decimal = ZERO
    sale_taxable_ltcg_usd: Decimal = ZERO
    total_ending_debt_usd: Decimal = ZERO
    total_ending_equity_usd: Decimal = ZERO


def init_property_runtime_states(
    properties: list[RealEstatePropertyConfig],
) -> dict[str, PropertyRuntimeState]:
    """Initialize mutable year-by-year tracking states for all enabled generic properties."""
    states: dict[str, PropertyRuntimeState] = {}
    for prop in properties:
        if not prop.enabled:
            continue
        ptax = prop.property_tax
        ins = prop.insurance_and_maintenance
        rent = prop.rental
        fx = (
            prop.fx_assumptions.spot_usd_per_native
            if prop.fx_assumptions
            else prop.acquisition_fx_usd_per_native
        )

        loan_states: dict[str, LoanRuntimeState] = {}
        for ln in prop.loans:
            if not ln.enabled:
                continue
            loan_states[ln.id] = LoanRuntimeState(
                loan_id=ln.id,
                balance=ln.current_balance,
                rate=ln.interest_rate_annual,
                monthly_payment=ln.monthly_payment,
                arm_has_reset=False,
            )

        states[prop.id] = PropertyRuntimeState(
            property_id=prop.id,
            market_value_native=prop.current_market_value_native,
            assessed_value_usd=ptax.current_assessed_value_usd if ptax else ZERO,
            parcel_assessments_usd=ptax.fixed_parcel_assessments_usd if ptax else ZERO,
            annual_insurance_usd=ins.annual_insurance_usd if ins else ZERO,
            annual_maintenance_usd=ins.annual_maintenance_usd if ins else ZERO,
            monthly_gross_rent_native=rent.monthly_gross_rent_native if rent else ZERO,
            annual_opex_native=rent.annual_opex_native if rent else ZERO,
            fed_pal_suspended_usd=rent.carryforwards_initial.federal_pal_suspended_usd
            if rent
            else ZERO,
            state_pal_suspended_usd=rent.carryforwards_initial.california_pal_suspended_usd
            if rent
            else ZERO,
            fx_usd_per_native=fx,
            sold=False,
            loans=loan_states,
        )
    return states


def _step_loan_year(
    *,
    year: int,
    loan: PropertyLoanConfig,
    lstate: LoanRuntimeState,
) -> tuple[Decimal, Decimal, Decimal]:
    """Advance one loan for `year`, updating `lstate` in place.

    Returns `(annual_payment, annual_interest, annual_principal)` in loan native currency.
    """
    if lstate.balance <= ZERO:
        return ZERO, ZERO, ZERO

    if loan.loan_type is LoanType.HELOC:
        heloc_cfg = PrimaryHelocConfig(
            enabled=loan.enabled,
            credit_limit_usd=loan.credit_limit,
            current_balance_usd=lstate.balance,
            interest_rate_annual=lstate.rate,
            monthly_payment_usd=lstate.monthly_payment,
            interest_only_until_date=loan.interest_only_until_date,
            payoff_date=loan.payoff_date,
            used_for_home_improvement=loan.used_for_home_improvement,
        )
        res = amortize_heloc_year(
            year=year,
            starting_balance=lstate.balance,
            cfg=heloc_cfg,
        )
        lstate.balance = res.ending_balance
        return res.annual_pi, res.annual_interest, res.annual_principal

    payoff = loan.payoff_date or date(year + 30, 12, 31)
    mres = amortize_mortgage_year(
        year=year,
        starting_balance=lstate.balance,
        annual_rate=lstate.rate,
        monthly_pi=lstate.monthly_payment,
        payoff_date=payoff,
        arm_reset_date=loan.arm_reset_date if loan.is_arm else None,
        arm_post_reset_rate=loan.arm_post_reset_rate_annual if loan.is_arm else None,
        arm_initial_rate=loan.interest_rate_annual if loan.is_arm else None,
        arm_initial_cap=loan.arm_initial_cap if loan.is_arm else None,
        arm_periodic_cap=loan.arm_periodic_cap if loan.is_arm else None,
        arm_lifetime_cap=loan.arm_lifetime_cap if loan.is_arm else None,
        arm_floor_rate=loan.arm_floor_rate if loan.is_arm else None,
        arm_reset_interval_months=loan.arm_reset_interval_months,
        arm_has_reset=lstate.arm_has_reset,
    )
    lstate.balance = mres.ending_balance
    lstate.rate = mres.ending_rate or lstate.rate
    lstate.monthly_payment = mres.ending_monthly_pi or lstate.monthly_payment
    lstate.arm_has_reset = mres.arm_has_reset
    return mres.annual_pi, mres.annual_interest, mres.annual_principal


def _annual_depreciation_usd(
    prop: RealEstatePropertyConfig,
    year: int,
    *,
    years_life: Decimal,
) -> Decimal:
    """Straight-line building depreciation in USD for a rental property."""
    rent = prop.rental
    if rent is None or years_life <= ZERO:
        return ZERO
    pis = rent.placed_in_service_date or prop.purchase_date
    if year < pis.year:
        return ZERO
    elapsed_years = year - pis.year
    if Decimal(elapsed_years) >= years_life:
        return ZERO
    building_native = (prop.purchase_price_native + prop.closing_costs_capitalized_native) * (
        ONE - rent.land_value_pct
    )
    building_usd = (
        building_native * prop.acquisition_fx_usd_per_native + prop.capital_improvements_usd
    )
    annual_dep = building_usd / years_life
    if year == pis.year:
        # Mid-month convention for first year
        months_in_service = Decimal(12 - pis.month) + Decimal("0.5")
        return quantize_cents(annual_dep * months_in_service / TWELVE)
    return quantize_cents(annual_dep)


def project_generic_properties_year(
    *,
    year: int,
    year_index: int,
    properties: list[RealEstatePropertyConfig],
    states: dict[str, PropertyRuntimeState],
    cpi_annual: Decimal,
    filing_status: FilingStatus,
) -> GenericRealEstateYearAggregate:
    """Advance all enabled generic properties by 1 calendar year and aggregate cash/tax flows."""
    cpi = ensure_decimal(cpi_annual)
    personal_outflow = ZERO
    rental_cf = ZERO
    ded_int_fed = ZERO
    ded_int_state = ZERO
    personal_prop_tax = ZERO
    sched_e_fed = ZERO
    sched_e_state = ZERO
    foreign_taxable = ZERO
    foreign_tax_paid = ZERO
    sec988_fx = ZERO
    sale_proceeds = ZERO
    sale_ltcg = ZERO
    total_debt = ZERO
    total_equity = ZERO

    for prop in properties:
        if not prop.enabled or prop.id not in states:
            continue
        st = states[prop.id]
        if st.sold:
            continue
        if year < prop.purchase_date.year:
            continue

        # Update FX & market value for years after year_index 0
        if year_index > 0:
            if prop.fx_assumptions is not None and prop.fx_assumptions.annual_drift != ZERO:
                st.fx_usd_per_native = st.fx_usd_per_native * (
                    ONE + prop.fx_assumptions.annual_drift
                )
            apprec = (
                prop.home_appreciation_annual if prop.home_appreciation_annual is not None else cpi
            )
            st.market_value_native = quantize_cents(st.market_value_native * (ONE + apprec))
            if prop.property_tax is not None:
                cap = prop.property_tax.annual_assessment_cap
                growth = min(cpi, cap) if cap is not None else cpi
                st.assessed_value_usd = quantize_cents(
                    st.assessed_value_usd * (ONE + max(ZERO, growth))
                )
                st.parcel_assessments_usd = quantize_cents(
                    st.parcel_assessments_usd * (ONE + max(ZERO, cpi))
                )
            if prop.insurance_and_maintenance is not None:
                im = prop.insurance_and_maintenance
                im_rate = (cpi + im.inflation_spread_over_cpi) if im.inflate_with_cpi else ZERO
                st.annual_insurance_usd = quantize_cents(st.annual_insurance_usd * (ONE + im_rate))
                st.annual_maintenance_usd = quantize_cents(
                    st.annual_maintenance_usd * (ONE + im_rate)
                )
            if prop.rental is not None:
                st.monthly_gross_rent_native = quantize_cents(
                    st.monthly_gross_rent_native * (ONE + prop.rental.rent_inflation_native)
                )
                st.annual_opex_native = quantize_cents(
                    st.annual_opex_native * (ONE + prop.rental.opex_inflation_native)
                )

        fx = st.fx_usd_per_native if prop.native_currency != "USD" else ONE

        # Step all loans attached to this property
        prop_debt_service_usd = ZERO
        prop_interest_usd = ZERO
        prop_ded_int_fed = ZERO
        prop_ded_int_state = ZERO
        prop_ending_debt_usd = ZERO

        for loan in prop.loans:
            if not loan.enabled or loan.id not in st.loans:
                continue
            lstate = st.loans[loan.id]
            start_bal = lstate.balance
            loan_fx = fx if loan.currency != "USD" else ONE
            pmt_nat, int_nat, prin_nat = _step_loan_year(year=year, loan=loan, lstate=lstate)
            pmt_usd = quantize_cents(pmt_nat * loan_fx)
            int_usd = quantize_cents(int_nat * loan_fx)
            prop_debt_service_usd = quantize_cents(prop_debt_service_usd + pmt_usd)
            prop_interest_usd = quantize_cents(prop_interest_usd + int_usd)
            prop_ending_debt_usd = quantize_cents(prop_ending_debt_usd + lstate.balance * loan_fx)

            # Section 988 FX gain/loss on foreign-currency loan principal repayment
            if loan.currency != "USD" and prin_nat > ZERO:
                fx_gl = compute_sec988_mortgage_fx_gain_loss(
                    principal_paid_native=prin_nat,
                    origination_fx_usd_per_native=loan.origination_fx_usd_per_native,
                    payment_fx_usd_per_native=loan_fx,
                )
                sec988_fx = quantize_cents(sec988_fx + fx_gl)

            # Personal-use mortgage/HELOC deductibility proration
            if prop.property_type in (PropertyType.PRIMARY_RESIDENCE, PropertyType.SECOND_HOME):
                eligible = (loan.loan_type is not LoanType.HELOC) or loan.used_for_home_improvement
                if eligible and start_bal > ZERO and int_usd > ZERO:
                    avg_bal_usd = quantize_cents(
                        ((start_bal + lstate.balance) / Decimal("2")) * loan_fx
                    )
                    if avg_bal_usd > ZERO:
                        fed_ratio = min(ONE, loan.fed_deductible_debt_cap_usd / avg_bal_usd)
                        st_ratio = min(ONE, loan.state_deductible_debt_cap_usd / avg_bal_usd)
                        prop_ded_int_fed = quantize_cents(prop_ded_int_fed + int_usd * fed_ratio)
                        prop_ded_int_state = quantize_cents(prop_ded_int_state + int_usd * st_ratio)

        # Property tax + insurance + maintenance
        prop_tax_usd = ZERO
        if prop.property_tax is not None:
            prop_tax_usd = quantize_cents(
                st.assessed_value_usd * prop.property_tax.base_tax_rate + st.parcel_assessments_usd
            )
        ins_maint_usd = quantize_cents(st.annual_insurance_usd + st.annual_maintenance_usd)

        is_rental = prop.property_type in (PropertyType.US_RENTAL, PropertyType.FOREIGN_RENTAL)
        if is_rental and prop.rental is not None:
            gross_rent_nat = quantize_cents(st.monthly_gross_rent_native * TWELVE)
            eff_rent_nat = quantize_cents(gross_rent_nat * (ONE - prop.rental.vacancy_rate))
            eff_rent_usd = quantize_cents(eff_rent_nat * fx)
            opex_usd = quantize_cents(st.annual_opex_native * fx + prop_tax_usd + ins_maint_usd)

            dep_fed = _annual_depreciation_usd(
                prop, year, years_life=prop.rental.depreciation_years_federal
            )
            dep_st = _annual_depreciation_usd(
                prop, year, years_life=prop.rental.depreciation_years_state
            )

            raw_e_fed = quantize_cents(eff_rent_usd - opex_usd - prop_interest_usd - dep_fed)
            raw_e_st = quantize_cents(eff_rent_usd - opex_usd - prop_interest_usd - dep_st)

            # Passive Activity Loss (PAL) suspension & release
            if raw_e_fed < ZERO:
                st.fed_pal_suspended_usd = quantize_cents(st.fed_pal_suspended_usd + abs(raw_e_fed))
                net_e_fed = ZERO
            else:
                used = min(raw_e_fed, st.fed_pal_suspended_usd)
                st.fed_pal_suspended_usd = quantize_cents(st.fed_pal_suspended_usd - used)
                net_e_fed = quantize_cents(raw_e_fed - used)

            if raw_e_st < ZERO:
                st.state_pal_suspended_usd = quantize_cents(
                    st.state_pal_suspended_usd + abs(raw_e_st)
                )
                net_e_st = ZERO
            else:
                used_st = min(raw_e_st, st.state_pal_suspended_usd)
                st.state_pal_suspended_usd = quantize_cents(st.state_pal_suspended_usd - used_st)
                net_e_st = quantize_cents(raw_e_st - used_st)

            ftax_usd = ZERO
            if (
                prop.property_type is PropertyType.FOREIGN_RENTAL
                and prop.rental.foreign_income_tax_effective_rate > ZERO
            ):
                foreign_noi_usd = max(
                    ZERO, quantize_cents(eff_rent_usd - opex_usd - prop_interest_usd)
                )
                ftax_usd = quantize_cents(
                    foreign_noi_usd * prop.rental.foreign_income_tax_effective_rate
                )
                foreign_tax_paid = quantize_cents(foreign_tax_paid + ftax_usd)
                foreign_taxable = quantize_cents(foreign_taxable + max(ZERO, net_e_fed))

            prop_net_cf = quantize_cents(eff_rent_usd - opex_usd - prop_debt_service_usd - ftax_usd)
            rental_cf = quantize_cents(rental_cf + prop_net_cf)
            sched_e_fed = quantize_cents(sched_e_fed + net_e_fed)
            sched_e_state = quantize_cents(sched_e_state + net_e_st)
        else:
            # Primary residence, second home, or land
            outflow = quantize_cents(prop_debt_service_usd + prop_tax_usd + ins_maint_usd)
            personal_outflow = quantize_cents(personal_outflow + outflow)
            personal_prop_tax = quantize_cents(personal_prop_tax + prop_tax_usd)
            ded_int_fed = quantize_cents(ded_int_fed + prop_ded_int_fed)
            ded_int_state = quantize_cents(ded_int_state + prop_ded_int_state)

        # Planned sale in this calendar year
        if prop.planned_sale_date is not None and prop.planned_sale_date.year == year:
            gross_sale_usd = quantize_cents(st.market_value_native * fx)
            selling_costs = quantize_cents(gross_sale_usd * prop.selling_cost_pct)
            net_sale = quantize_cents(gross_sale_usd - selling_costs - prop_ending_debt_usd)
            basis_usd = quantize_cents(
                (prop.purchase_price_native + prop.closing_costs_capitalized_native)
                * prop.acquisition_fx_usd_per_native
                + prop.capital_improvements_usd
            )
            raw_gain = max(ZERO, quantize_cents(gross_sale_usd - selling_costs - basis_usd))
            exclusion = ZERO
            if prop.property_type is PropertyType.PRIMARY_RESIDENCE:
                exclusion = (
                    Decimal("500000.00")
                    if filing_status is FilingStatus.MFJ
                    else Decimal("250000.00")
                )
            taxable_gain = max(ZERO, quantize_cents(raw_gain - exclusion))
            sale_proceeds = quantize_cents(sale_proceeds + max(ZERO, net_sale))
            sale_ltcg = quantize_cents(sale_ltcg + taxable_gain)
            # Release any remaining PALs on disposition of a rental property
            if is_rental:
                sched_e_fed = quantize_cents(sched_e_fed - st.fed_pal_suspended_usd)
                sched_e_state = quantize_cents(sched_e_state - st.state_pal_suspended_usd)
                st.fed_pal_suspended_usd = ZERO
                st.state_pal_suspended_usd = ZERO
            st.sold = True
            for lstate in st.loans.values():
                lstate.balance = ZERO
            prop_ending_debt_usd = ZERO
            prop_equity_usd = ZERO
        else:
            prop_val_usd = quantize_cents(st.market_value_native * fx)
            prop_equity_usd = quantize_cents(max(ZERO, prop_val_usd - prop_ending_debt_usd))

        total_debt = quantize_cents(total_debt + prop_ending_debt_usd)
        total_equity = quantize_cents(total_equity + prop_equity_usd)

    return GenericRealEstateYearAggregate(
        personal_housing_outflow_usd=personal_outflow,
        rental_net_cash_flow_usd=rental_cf,
        deductible_mortgage_interest_fed_usd=ded_int_fed,
        deductible_mortgage_interest_state_usd=ded_int_state,
        personal_property_tax_usd=personal_prop_tax,
        schedule_e_net_fed_usd=sched_e_fed,
        schedule_e_net_state_usd=sched_e_state,
        foreign_taxable_income_usd=foreign_taxable,
        foreign_income_tax_paid_usd=foreign_tax_paid,
        sec988_ordinary_fx_usd=sec988_fx,
        sale_net_proceeds_usd=sale_proceeds,
        sale_taxable_ltcg_usd=sale_ltcg,
        total_ending_debt_usd=total_debt,
        total_ending_equity_usd=total_equity,
    )
