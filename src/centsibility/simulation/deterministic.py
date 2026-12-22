"""Exact-Decimal deterministic multi-decade audit ledger & mortgage payoff comparator.

Produces a year-by-year inspectable audit ledger linking:
- Household ages, Social Security claiming adjustments, and inflation curves
- Primary California residence (P&I, Prop 13, CPI+ ins/maint) + early payoff comparison
- Foreign rental properties (cash flow, dual 30/40-yr ADS, Fed/CA PALs, FTC, Sec 988)
- MAGI-first withdrawal solver, Roth 5-year ladder, taxes (Fed+CA), Covered CA ACA, and IRMAA
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal

from centsibility.config import (
    AccountConfig,
    CentsibilityConfig,
    FilingStatus,
    HouseholdMemberConfig,
    LotSelectionStrategy,
    TaxBucket,
)
from centsibility.domain.income import project_income_streams_year
from centsibility.domain.liquidity_gate import (
    PENALTY_FREE_AGE,
    RULE_OF_55_ELIGIBLE_BUCKETS,
    RothAccountState,
    RothConversionCohort,
    TaxableLotState,
    compute_sepp_annual_amount,
    is_sepp_obligation_active,
)
from centsibility.domain.real_estate import (
    ForeignRentalState,
    PrimaryResidenceState,
    apply_aggregate_passive_loss_rules,
    compute_home_sale_economics,
    simulate_foreign_rental_year,
    simulate_primary_residence_year,
)
from centsibility.domain.real_estate_generic import (
    init_property_runtime_states,
    project_generic_properties_year,
)
from centsibility.domain.taxes_us_ca import compute_rmd
from centsibility.domain.withdrawal_solver import (
    PortfolioState,
    YearSolveInput,
    YearSolveResult,
    solve_retirement_year,
)
from centsibility.money import ONE, TWELVE, ZERO, ensure_decimal, quantize_cents


@dataclass(frozen=True)
class NonHousingSpendingProfile:
    """Annual base-year non-housing spending breakdown (excludes primary residence P&I/tax/ins)."""

    essential_ongoing_usd: Decimal
    discretionary_ongoing_usd: Decimal
    ends_at_retirement_usd: Decimal = ZERO
    dated_expenses: tuple[tuple[str, Decimal, date], ...] = ()


@dataclass(frozen=True)
class HomeSaleScenario:
    """Optional what-if scenario for selling the primary residence in `sell_year`."""

    sell_year: int
    selling_cost_pct: Decimal = Decimal("0.06")
    post_sale_monthly_housing_usd: Decimal = ZERO


@dataclass(frozen=True)
class LedgerYearRow:
    """Single inspectable year in the deterministic audit ledger."""

    year: int
    member_ages: tuple[int, ...]
    inflation_factor: Decimal
    is_retired: bool

    # Spending & real estate
    essential_non_housing_usd: Decimal
    discretionary_non_housing_usd: Decimal
    primary_housing_outflow_usd: Decimal
    total_spending_usd: Decimal
    primary_mortgage_balance_usd: Decimal
    foreign_rental_net_cf_usd: Decimal
    foreign_rental_sched_e_fed_usd: Decimal
    foreign_rental_sched_e_ca_usd: Decimal
    foreign_rental_pal_fed_usd: Decimal
    foreign_rental_pal_ca_usd: Decimal
    sec988_fx_gain_loss_usd: Decimal
    sec988_warnings: tuple[str, ...]

    # Solver & tax / ACA audit
    solve_result: YearSolveResult
    starting_portfolio_usd: Decimal
    ending_portfolio_usd: Decimal
    ending_home_equity_usd: Decimal
    ending_net_worth_usd: Decimal
    home_sale_net_proceeds_usd: Decimal = ZERO
    home_sale_taxable_gain_usd: Decimal = ZERO
    work_expenses_usd: Decimal = ZERO
    dated_expenses_usd: Decimal = ZERO
    ending_foreign_rental_equity_usd: Decimal = ZERO


@dataclass(frozen=True)
class DeterministicResult:
    rows: tuple[LedgerYearRow, ...]
    total_shortfall_usd: Decimal
    years_with_aca_cliff: int
    total_fed_tax_usd: Decimal
    total_ca_tax_usd: Decimal
    total_aca_premiums_usd: Decimal
    ending_portfolio_usd: Decimal
    ending_net_worth_usd: Decimal


@dataclass(frozen=True)
class MortgagePayoffScenarioSummary:
    label: str
    payoff_year: int | None
    payoff_year_extra_tax_and_aca_usd: Decimal
    post_payoff_annual_housing_savings_usd: Decimal
    ending_portfolio_usd: Decimal
    ending_net_worth_usd: Decimal
    net_worth_delta_vs_keep_usd: Decimal
    years_with_aca_cliff: int
    total_shortfall_usd: Decimal
    result: DeterministicResult


@dataclass(frozen=True)
class MortgagePayoffComparison:
    keep_mortgage: MortgagePayoffScenarioSummary
    early_payoff_scenarios: tuple[MortgagePayoffScenarioSummary, ...]


def compute_ss_claiming_multiplier(claiming_age: int) -> Decimal:
    """Standard SSA adjustment vs. FRA 67 (early reduction down to 70%, delayed credits to 124%)."""
    fra = 67
    if claiming_age == fra:
        return ONE
    if claiming_age > fra:
        return ONE + Decimal("0.08") * Decimal(claiming_age - fra)
    # 36 months at 5/9% per month (-20%), remaining up to 24 months at 5/12% per month (-10%)
    months_early = (fra - claiming_age) * 12
    first_36 = min(36, months_early)
    extra = max(0, months_early - 36)
    reduction = (Decimal(first_36) * Decimal("5") / Decimal("900")) + (
        Decimal(extra) * Decimal("5") / Decimal("1200")
    )
    return ONE - reduction


def _member_age_in_year(member: HouseholdMemberConfig, year: int) -> int:
    return year - member.birth_date.year


def _weighted_return(weights: Mapping[str, Decimal], returns: Mapping[str, Decimal]) -> Decimal:
    return sum((w * returns.get(asset, ZERO) for asset, w in weights.items()), ZERO)


def _default_portfolio_from_config(
    cfg: CentsibilityConfig,
    initial_balances: Mapping[str, Decimal] | None = None,
    initial_lots: tuple[TaxableLotState, ...] | None = None,
) -> PortfolioState:
    """Build starting PortfolioState from config + optional account balance/lot overrides."""
    bal_map = initial_balances or {}

    cash_usd = ZERO
    cash_exempt_pct = Decimal("0.98")
    lots_list: list[TaxableLotState] = list(initial_lots) if initial_lots is not None else []
    trad_r55 = ZERO
    trad_other = ZERO
    trad_ira = ZERO
    roth_total = ZERO
    roth_contrib = ZERO
    roth_cohorts: list[RothConversionCohort] = []
    hsa_bal = ZERO
    hsa_receipts = ZERO

    for acct in cfg.accounts:
        bal = ensure_decimal(bal_map.get(acct.id, ZERO), field_name=f"balance[{acct.id}]")
        if acct.tax_bucket is TaxBucket.CASH_TREASURY:
            cash_usd = quantize_cents(cash_usd + bal)
            cash_exempt_pct = acct.ca_treasury_exempt_pct
        elif acct.tax_bucket is TaxBucket.TAXABLE_BROKERAGE:
            if initial_lots is None and bal > ZERO:
                # Default synthetic lot (70% basis) if detailed lots not supplied
                lots_list.append(
                    TaxableLotState(
                        lot_id=f"{acct.id}_default",
                        symbol="INDEX",
                        acquired_date=date(cfg.simulation_assumptions.start_year - 4, 1, 15),
                        cost_basis=quantize_cents(bal * Decimal("0.70")),
                        market_value=quantize_cents(bal),
                    )
                )
        elif acct.tax_bucket in RULE_OF_55_ELIGIBLE_BUCKETS and acct.rule_of_55_eligible:
            trad_r55 = quantize_cents(trad_r55 + bal)
        elif acct.tax_bucket is TaxBucket.TRADITIONAL_IRA:
            trad_other = quantize_cents(trad_other + bal)
            trad_ira = quantize_cents(trad_ira + bal)
        elif acct.tax_bucket in (TaxBucket.TRADITIONAL_401K, TaxBucket.TRADITIONAL_403B):
            trad_other = quantize_cents(trad_other + bal)
        elif acct.tax_bucket in (TaxBucket.ROTH_IRA, TaxBucket.ROTH_401K):
            roth_total = quantize_cents(roth_total + bal)
            roth_contrib = quantize_cents(roth_contrib + acct.original_contributions_usd)
            for c in acct.conversion_cohorts:
                roth_cohorts.append(
                    RothConversionCohort(
                        tax_year=c.tax_year,
                        taxable_remaining=c.taxable_converted_usd,
                        nontaxable_remaining=c.nontaxable_converted_usd,
                    )
                )
        elif acct.tax_bucket is TaxBucket.HSA:
            hsa_bal = quantize_cents(hsa_bal + bal)
            hsa_receipts = quantize_cents(hsa_receipts + acct.unreimbursed_medical_receipts_usd)

    basis_8606 = quantize_cents(
        sum((m.form_8606_nondeductible_basis_usd for m in cfg.household.members), ZERO)
    )

    return PortfolioState(
        cash_treasury_usd=cash_usd,
        cash_treasury_ca_exempt_pct=cash_exempt_pct,
        taxable_lots=tuple(lots_list),
        traditional_401k_rule55_usd=trad_r55,
        traditional_other_usd=trad_other,
        traditional_ira_usd=trad_ira,
        form_8606_nondeductible_basis_usd=basis_8606,
        roth_state=RothAccountState(
            total_balance=roth_total,
            original_contributions=roth_contrib,
            cohorts=tuple(sorted(roth_cohorts, key=lambda c: c.tax_year)),
        ),
        hsa_balance_usd=hsa_bal,
        hsa_unreimbursed_receipts_usd=hsa_receipts,
    )


def _bucket_expected_return(
    accounts: list[AccountConfig],
    buckets: set[TaxBucket],
    returns: Mapping[str, Decimal],
    default: Decimal,
) -> Decimal:
    matching = [a for a in accounts if a.tax_bucket in buckets]
    if not matching:
        return default
    total = sum((_weighted_return(a.asset_class_weights, returns) for a in matching), ZERO)
    return total / Decimal(len(matching))


def _grow_portfolio(
    portfolio: PortfolioState,
    *,
    cash_return: Decimal,
    taxable_price_return: Decimal,
    trad_return: Decimal,
    roth_return: Decimal,
    hsa_return: Decimal,
) -> PortfolioState:
    """Apply annual nominal returns to ending portfolio balances (preserving tax-lot basis)."""
    grown_lots = tuple(
        TaxableLotState(
            lot_id=lot.lot_id,
            symbol=lot.symbol,
            acquired_date=lot.acquired_date,
            cost_basis=lot.cost_basis,
            market_value=quantize_cents(lot.market_value * (ONE + taxable_price_return)),
        )
        for lot in portfolio.taxable_lots
    )
    return replace(
        portfolio,
        cash_treasury_usd=quantize_cents(portfolio.cash_treasury_usd * (ONE + cash_return)),
        taxable_lots=grown_lots,
        traditional_401k_rule55_usd=quantize_cents(
            portfolio.traditional_401k_rule55_usd * (ONE + trad_return)
        ),
        traditional_other_usd=quantize_cents(portfolio.traditional_other_usd * (ONE + trad_return)),
        traditional_ira_usd=(
            quantize_cents(portfolio.traditional_ira_usd * (ONE + trad_return))
            if portfolio.traditional_ira_usd is not None
            else None
        ),
        roth_state=replace(
            portfolio.roth_state,
            total_balance=quantize_cents(portfolio.roth_state.total_balance * (ONE + roth_return)),
        ),
        hsa_balance_usd=quantize_cents(portfolio.hsa_balance_usd * (ONE + hsa_return)),
    )


def _compute_taxable_dividend_assumptions(
    taxable_accounts: list[AccountConfig],
    bal_map: Mapping[str, Decimal],
) -> tuple[Decimal, Decimal]:
    """Compute balance-weighted (dividend_yield, qualified_dividend_ratio) across taxable accts."""
    if not taxable_accounts:
        return Decimal("0.018"), Decimal("0.85")
    taxable_bal_total = sum(
        (max(ZERO, ensure_decimal(bal_map.get(a.id, ZERO))) for a in taxable_accounts), ZERO
    )
    if taxable_bal_total > ZERO:
        avg_div = (
            sum(
                (
                    max(ZERO, ensure_decimal(bal_map.get(a.id, ZERO))) * a.dividend_yield
                    for a in taxable_accounts
                ),
                ZERO,
            )
            / taxable_bal_total
        )
        avg_qual = (
            sum(
                (
                    max(ZERO, ensure_decimal(bal_map.get(a.id, ZERO))) * a.qualified_dividend_ratio
                    for a in taxable_accounts
                ),
                ZERO,
            )
            / taxable_bal_total
        )
        return avg_div, avg_qual
    n = Decimal(len(taxable_accounts))
    return (
        sum((a.dividend_yield for a in taxable_accounts), ZERO) / n,
        sum((a.qualified_dividend_ratio for a in taxable_accounts), ZERO) / n,
    )


def _compute_owner_trad_shares(
    cfg: CentsibilityConfig,
    bal_map: Mapping[str, Decimal],
) -> dict[str, Decimal]:
    """Compute per-member Traditional balance shares from account owners (for RMDs & SEPP)."""
    trad_buckets = {
        TaxBucket.TRADITIONAL_401K,
        TaxBucket.TRADITIONAL_403B,
        TaxBucket.TRADITIONAL_IRA,
    }
    member_trad_start: dict[str, Decimal] = {m.id: ZERO for m in cfg.household.members}
    for acct in cfg.accounts:
        if acct.tax_bucket in trad_buckets and acct.owner_id in member_trad_start:
            member_trad_start[acct.owner_id] = quantize_cents(
                member_trad_start[acct.owner_id]
                + max(ZERO, ensure_decimal(bal_map.get(acct.id, ZERO)))
            )
    total_owner_trad = sum(member_trad_start.values(), ZERO)
    if total_owner_trad > ZERO:
        return {mid: bal / total_owner_trad for mid, bal in member_trad_start.items()}
    eq_share = ONE / Decimal(len(cfg.household.members))
    return {m.id: eq_share for m in cfg.household.members}


def run_deterministic_simulation(
    cfg: CentsibilityConfig,
    *,
    initial_balances: Mapping[str, Decimal] | None = None,
    initial_lots: tuple[TaxableLotState, ...] | None = None,
    spending_profile: NonHousingSpendingProfile | None = None,
    pre_retirement_earned_income_usd: Decimal = ZERO,
    primary_payoff_year: int | None = None,
    home_sale: HomeSaleScenario | None = None,
    enhanced_8_5_override: bool | None = None,
    lot_strategy_override: LotSelectionStrategy | None = None,
    cash_buffer_months: int = 0,
    fx_overrides: Mapping[int, Decimal] | None = None,
    end_year_override: int | None = None,
) -> DeterministicResult:
    """Run an exact-Decimal multi-decade deterministic simulation returning an audit ledger."""
    start_year = cfg.simulation_assumptions.start_year
    max_horizon = max(m.birth_date.year + m.life_expectancy_age for m in cfg.household.members)
    end_year = end_year_override if end_year_override is not None else max_horizon

    spend = spending_profile or NonHousingSpendingProfile(
        essential_ongoing_usd=Decimal("32000.00"),
        discretionary_ongoing_usd=Decimal("18000.00"),
        ends_at_retirement_usd=Decimal("3480.00"),
    )

    aca_cfg = cfg.aca_covered_ca
    if enhanced_8_5_override is not None:
        aca_cfg = aca_cfg.model_copy(update={"enhanced_8_5_cap_enabled": enhanced_8_5_override})

    portfolio = _default_portfolio_from_config(cfg, initial_balances, initial_lots)

    primary_cfg = cfg.primary_residence_ca
    primary_state = (
        PrimaryResidenceState.from_config(primary_cfg)
        if (primary_cfg is not None and primary_cfg.enabled)
        else None
    )
    # H11: Guard home_value with `primary_cfg.enabled` so disabled homes add $0 to net worth
    home_value = (
        primary_cfg.current_market_value_usd
        if (primary_cfg is not None and primary_cfg.enabled)
        else ZERO
    )

    rental_states: dict[str, ForeignRentalState] = {
        r.id: ForeignRentalState.from_config(r) for r in cfg.foreign_rental_properties
    }

    returns = cfg.simulation_assumptions.expected_returns_nominal
    cpi = cfg.simulation_assumptions.cpi_annual
    med_cpi = cpi + aca_cfg.medical_inflation_spread_over_cpi

    cash_yield = returns.get("cash_treasury", Decimal("0.035"))
    taxable_accounts = [a for a in cfg.accounts if a.tax_bucket is TaxBucket.TAXABLE_BROKERAGE]
    bal_map = initial_balances or {}
    avg_div_yield, avg_qual_ratio = _compute_taxable_dividend_assumptions(taxable_accounts, bal_map)
    taxable_total_ret = _bucket_expected_return(
        cfg.accounts, {TaxBucket.TAXABLE_BROKERAGE}, returns, Decimal("0.065")
    )
    taxable_price_ret = max(Decimal("-0.50"), taxable_total_ret - avg_div_yield)
    trad_ret = _bucket_expected_return(
        cfg.accounts,
        {TaxBucket.TRADITIONAL_401K, TaxBucket.TRADITIONAL_403B, TaxBucket.TRADITIONAL_IRA},
        returns,
        Decimal("0.065"),
    )
    roth_ret = _bucket_expected_return(
        cfg.accounts, {TaxBucket.ROTH_IRA, TaxBucket.ROTH_401K}, returns, Decimal("0.072")
    )
    hsa_accounts = [a for a in cfg.accounts if a.tax_bucket is TaxBucket.HSA]
    hsa_ret = _bucket_expected_return(cfg.accounts, {TaxBucket.HSA}, returns, Decimal("0.068"))
    hsa_ca_drag_yield = (
        hsa_accounts[0].dividend_yield + hsa_accounts[0].annual_turnover_gain_rate
        if hsa_accounts
        else ZERO
    )
    rule55_account_eligible = any(a.rule_of_55_eligible for a in cfg.accounts)
    effective_lot_strategy = (
        lot_strategy_override
        if lot_strategy_override is not None
        else (
            taxable_accounts[0].lot_selection_strategy
            if taxable_accounts
            else LotSelectionStrategy.HIGH_BASIS_FIRST
        )
    )

    primary_member = cfg.household.members[0]
    primary_sep_age = Decimal(primary_member.retirement_date.year - primary_member.birth_date.year)
    sepp_start_year: int | None = None
    sepp_annual_usd = ZERO

    owner_trad_shares = _compute_owner_trad_shares(cfg, bal_map)

    # Aggregate suspended Form 8582 / FTB 3801 PAL carryforwards across all rental properties (H6)
    agg_pal_fed = quantize_cents(
        sum(
            (
                r.carryforwards_initial.federal_pal_suspended_usd
                for r in cfg.foreign_rental_properties
            ),
            ZERO,
        )
    )
    agg_pal_ca = quantize_cents(
        sum(
            (
                r.carryforwards_initial.california_pal_suspended_usd
                for r in cfg.foreign_rental_properties
            ),
            ZERO,
        )
    )

    ftc_carryforward = quantize_cents(
        sum(
            (
                r.carryforwards_initial.federal_ftc_carryforward_usd
                for r in cfg.foreign_rental_properties
            ),
            ZERO,
        )
    )
    # H9: Seed prior 2 years' MAGI for Year 1 & Year 2 IRMAA lookback
    magi_history: dict[int, Decimal] = {
        start_year - 2: cfg.household.two_years_ago_magi_usd,
        start_year - 1: cfg.household.prior_year_magi_usd,
    }

    rows: list[LedgerYearRow] = []
    inf_factor = ONE
    med_inf_factor = ONE
    home_sold = False
    generic_prop_states = init_property_runtime_states(cfg.properties)
    home_appr_rate = (
        primary_cfg.home_appreciation_annual
        if (primary_cfg is not None and primary_cfg.home_appreciation_annual is not None)
        else cpi
    )

    for year in range(start_year, end_year + 1):
        ages = tuple(_member_age_in_year(m, year) for m in cfg.household.members)
        primary_age = Decimal(ages[0])
        is_retired = all(year >= m.retirement_date.year for m in cfg.household.members)
        starting_port_usd = portfolio.total_portfolio_usd

        # 1. Primary CA residence (with optional "sell home in year Y" what-if)
        home_sale_proceeds = ZERO
        home_sale_taxable_gain = ZERO
        if (
            home_sale is not None
            and not home_sold
            and year == home_sale.sell_year
            and primary_cfg is not None
            and primary_state is not None
        ):
            econ = compute_home_sale_economics(
                gross_sale_price_usd=home_value,
                selling_cost_pct=home_sale.selling_cost_pct,
                mortgage_balance_usd=primary_state.mortgage_balance_usd,
                heloc_balance_usd=primary_state.heloc_balance_usd,
                purchase_price_usd=primary_cfg.purchase_price_usd,
                capital_improvements_usd=primary_cfg.capital_improvements_usd,
                filing_status=cfg.household.filing_status,
            )
            home_sale_proceeds = econ.net_sale_proceeds_usd
            home_sale_taxable_gain = econ.taxable_ltcg_usd
            # Deposit net proceeds (before cap-gains tax) into cash buffer so solver can pay tax
            portfolio = replace(
                portfolio,
                cash_treasury_usd=quantize_cents(portfolio.cash_treasury_usd + home_sale_proceeds),
            )
            primary_state = None
            home_value = ZERO
            home_sold = True

        if home_sold and home_sale is not None:
            housing_outflow = quantize_cents(
                home_sale.post_sale_monthly_housing_usd * TWELVE * inf_factor
            )
            mort_int_fed = ZERO
            mort_int_ca = ZERO
            prop_tax = ZERO
            mort_bal_end = ZERO
        elif primary_cfg is not None and primary_state is not None:
            res_primary = simulate_primary_residence_year(
                year=year,
                cfg=primary_cfg,
                state=primary_state,
                cpi_annual=cpi,
                pay_off_in_full=(primary_payoff_year == year),
            )
            primary_state = res_primary.ending_state
            housing_outflow = res_primary.total_housing_cash_outflow_usd
            mort_int_fed = res_primary.deductible_interest_fed_usd
            mort_int_ca = res_primary.deductible_interest_ca_usd
            prop_tax = res_primary.property_tax_usd
            mort_bal_end = quantize_cents(
                res_primary.ending_state.mortgage_balance_usd
                + res_primary.ending_state.heloc_balance_usd
            )
            home_value = quantize_cents(home_value * (ONE + home_appr_rate))
        else:
            housing_outflow = ZERO
            mort_int_fed = ZERO
            mort_int_ca = ZERO
            prop_tax = ZERO
            mort_bal_end = ZERO

        # 2. Foreign rental properties (aggregate Form 8582 / FTB 3801 PAL + §469(i) allowance)
        rental_cf_usd = ZERO
        pre_pal_fed_list: list[Decimal] = []
        pre_pal_ca_list: list[Decimal] = []
        foreign_tax_usd = ZERO
        sec988_total = ZERO
        sec988_warns: list[str] = []
        foreign_rental_equity_usd = ZERO

        for rental in cfg.foreign_rental_properties:
            years_from_start = year - start_year
            fx_rate = (
                fx_overrides[year]
                if (fx_overrides and year in fx_overrides)
                else rental.fx_assumptions.spot_usd_per_native
                * ((ONE + rental.fx_assumptions.annual_drift) ** years_from_start)
            )
            r_res = simulate_foreign_rental_year(
                year=year,
                cfg=rental,
                state=rental_states[rental.id],
                fx_usd_per_native=fx_rate,
            )
            rental_states[rental.id] = r_res.ending_state
            rental_cf_usd = quantize_cents(rental_cf_usd + r_res.net_cash_flow_usd)
            pre_pal_fed_list.append(r_res.schedule_e_pre_pal_fed_usd)
            pre_pal_ca_list.append(r_res.schedule_e_pre_pal_ca_usd)
            foreign_tax_usd = quantize_cents(foreign_tax_usd + r_res.foreign_income_tax_usd)
            sec988_total = quantize_cents(sec988_total + r_res.sec988_fx_gain_loss_usd)
            sec988_warns.extend(r_res.sec988_warnings)
            # Estimate foreign rental equity in USD (appreciated purchase price - ending mortgage)
            est_val_native = rental.purchase_price_native * (
                (ONE + rental.operations.rent_inflation_native) ** years_from_start
            )
            prop_eq_usd = quantize_cents(
                max(ZERO, (est_val_native - r_res.ending_state.mortgage_balance_native) * fx_rate)
            )
            foreign_rental_equity_usd = quantize_cents(foreign_rental_equity_usd + prop_eq_usd)

        # 3. Spending (essential + discretionary + ends_at_retirement + dated expenses)
        ess_non_house = quantize_cents(spend.essential_ongoing_usd * inf_factor)
        disc_non_house = quantize_cents(spend.discretionary_ongoing_usd * inf_factor)
        work_exp = ZERO if is_retired else quantize_cents(spend.ends_at_retirement_usd * inf_factor)
        dated_exp = ZERO
        for _, base_amt, end_dt in spend.dated_expenses:
            if date(year, 1, 1) <= end_dt:
                dated_exp = quantize_cents(dated_exp + quantize_cents(base_amt * inf_factor))
        total_spending = quantize_cents(
            ess_non_house + disc_non_house + work_exp + dated_exp + housing_outflow
        )

        # 4. Social Security (birth-month prorated in the claiming year)
        gross_ss = ZERO
        for member, age in zip(cfg.household.members, ages, strict=True):
            if member.social_security.eligible and age >= member.social_security.claiming_age:
                mult = compute_ss_claiming_multiplier(member.social_security.claiming_age)
                full_annual_ss = member.social_security.pia_monthly_usd * TWELVE * mult * inf_factor
                if age == member.social_security.claiming_age:
                    months_elig = Decimal(12 - member.birth_date.month + 1)
                    annual_ss = quantize_cents(full_annual_ss * months_elig / TWELVE)
                else:
                    annual_ss = quantize_cents(full_annual_ss)
                gross_ss = quantize_cents(gross_ss + annual_ss)

        # 5. Mandatory RMDs (split by account owner_id) & optional 72(t) SEPP (primary share only)
        total_rmd = ZERO
        if portfolio.traditional_total_usd > ZERO:
            for member, age in zip(cfg.household.members, ages, strict=True):
                member_trad = quantize_cents(
                    portfolio.traditional_total_usd * owner_trad_shares[member.id]
                )
                total_rmd = quantize_cents(
                    total_rmd + compute_rmd(age, member.birth_date.year, member_trad)
                )

        sepp_due = ZERO
        if cfg.retirement_strategy.enable_72t_sepp and is_retired:
            primary_trad_bal = quantize_cents(
                portfolio.traditional_total_usd * owner_trad_shares[primary_member.id]
            )
            if sepp_start_year is None and primary_age < PENALTY_FREE_AGE:
                sepp_start_year = year
                sepp_annual_usd = compute_sepp_annual_amount(
                    account_balance=primary_trad_bal,
                    owner_age=ages[0],
                    method=cfg.retirement_strategy.sepp_method,
                )
            if sepp_start_year is not None and is_sepp_obligation_active(
                sepp_start_year=sepp_start_year, current_year=year, owner_age=primary_age
            ):
                sepp_due = min(sepp_annual_usd, portfolio.traditional_total_usd)

        # 6. Passive yields & CA HSA drag
        cash_interest = quantize_cents(portfolio.cash_treasury_usd * cash_yield)
        taxable_div_total = quantize_cents(portfolio.taxable_market_value_usd * avg_div_yield)
        qual_divs = quantize_cents(taxable_div_total * avg_qual_ratio)
        ord_divs = quantize_cents(taxable_div_total - qual_divs)
        hsa_ca_income = quantize_cents(portfolio.hsa_balance_usd * hsa_ca_drag_yield)

        earned_inc = (
            ZERO if is_retired else quantize_cents(pre_retirement_earned_income_usd * inf_factor)
        )
        inc_summary = project_income_streams_year(
            year=year,
            base_year=start_year,
            streams=cfg.income_streams,
            members=cfg.household.members,
            filing_status=cfg.household.filing_status,
            inflation_factor=inf_factor,
        )
        if cfg.income_streams:
            earned_inc = quantize_cents(earned_inc + inc_summary.taxable_ordinary_income_usd)
            home_sale_taxable_gain = quantize_cents(
                home_sale_taxable_gain + inc_summary.ltcg_income_usd
            )
            if inc_summary.ltcg_income_usd > ZERO:
                portfolio = replace(
                    portfolio,
                    cash_treasury_usd=quantize_cents(
                        portfolio.cash_treasury_usd + inc_summary.ltcg_income_usd
                    ),
                )
            # Credit retirement-account contributions (pre-tax 401k + match, Roth, HSA)
            trad_add = quantize_cents(
                inc_summary.pretax_401k_contribution_usd + inc_summary.employer_match_usd
            )
            if (
                trad_add > ZERO
                or inc_summary.roth_contribution_usd > ZERO
                or inc_summary.hsa_contribution_usd > ZERO
            ):
                updated_roth = portfolio.roth_state
                if inc_summary.roth_contribution_usd > ZERO:
                    updated_roth = replace(
                        updated_roth,
                        total_balance=quantize_cents(
                            updated_roth.total_balance + inc_summary.roth_contribution_usd
                        ),
                        original_contributions=quantize_cents(
                            updated_roth.original_contributions + inc_summary.roth_contribution_usd
                        ),
                    )
                portfolio = replace(
                    portfolio,
                    traditional_other_usd=quantize_cents(
                        portfolio.traditional_other_usd + trad_add
                    ),
                    roth_state=updated_roth,
                    hsa_balance_usd=quantize_cents(
                        portfolio.hsa_balance_usd + inc_summary.hsa_contribution_usd
                    ),
                )

        # Aggregate PAL rules across all rental properties (H6: §469(i) $25k allowance)
        if cfg.foreign_rental_properties:
            est_magi_ex_pal = quantize_cents(
                earned_inc
                + gross_ss
                + cash_interest
                + taxable_div_total
                + total_rmd
                + sepp_due
                + max(ZERO, sec988_total)
                + home_sale_taxable_gain
            )
            is_mfs = cfg.household.filing_status is FilingStatus.MFS
            sched_e_fed, agg_pal_fed, _ = apply_aggregate_passive_loss_rules(
                pre_pal_net_incomes_usd=pre_pal_fed_list,
                prior_suspended_pal_usd=agg_pal_fed,
                modified_agi_ex_pal_usd=est_magi_ex_pal,
                is_mfs=is_mfs,
                active_participation=True,
            )
            sched_e_ca, agg_pal_ca, _ = apply_aggregate_passive_loss_rules(
                pre_pal_net_incomes_usd=pre_pal_ca_list,
                prior_suspended_pal_usd=agg_pal_ca,
                modified_agi_ex_pal_usd=max(ZERO, quantize_cents(est_magi_ex_pal - gross_ss)),
                is_mfs=is_mfs,
                active_participation=True,
            )
            pal_fed_end = agg_pal_fed
            pal_ca_end = agg_pal_ca
        else:
            sched_e_fed = ZERO
            sched_e_ca = ZERO
            pal_fed_end = ZERO
            pal_ca_end = ZERO

        # Generic multi-property / multi-loan real estate aggregation
        if cfg.properties:
            gen_re = project_generic_properties_year(
                year=year,
                year_index=year - start_year,
                properties=cfg.properties,
                states=generic_prop_states,
                cpi_annual=cpi,
                filing_status=cfg.household.filing_status,
            )
            housing_outflow = quantize_cents(housing_outflow + gen_re.personal_housing_outflow_usd)
            total_spending = quantize_cents(total_spending + gen_re.personal_housing_outflow_usd)
            rental_cf_usd = quantize_cents(rental_cf_usd + gen_re.rental_net_cash_flow_usd)
            mort_int_fed = quantize_cents(
                mort_int_fed + gen_re.deductible_mortgage_interest_fed_usd
            )
            mort_int_ca = quantize_cents(
                mort_int_ca + gen_re.deductible_mortgage_interest_state_usd
            )
            prop_tax = quantize_cents(prop_tax + gen_re.personal_property_tax_usd)
            sched_e_fed = quantize_cents(sched_e_fed + gen_re.schedule_e_net_fed_usd)
            sched_e_ca = quantize_cents(sched_e_ca + gen_re.schedule_e_net_state_usd)
            foreign_tax_usd = quantize_cents(foreign_tax_usd + gen_re.foreign_income_tax_paid_usd)
            sec988_total = quantize_cents(sec988_total + gen_re.sec988_ordinary_fx_usd)
            home_sale_taxable_gain = quantize_cents(
                home_sale_taxable_gain + gen_re.sale_taxable_ltcg_usd
            )
            if gen_re.sale_net_proceeds_usd > ZERO:
                portfolio = replace(
                    portfolio,
                    cash_treasury_usd=quantize_cents(
                        portfolio.cash_treasury_usd + gen_re.sale_net_proceeds_usd
                    ),
                )
            generic_re_equity = gen_re.total_ending_equity_usd
            generic_re_debt = gen_re.total_ending_debt_usd
        else:
            generic_re_equity = ZERO
            generic_re_debt = ZERO

        # Turning-65 birth-month proration for ACA vs Medicare + age 59.5 fractional check
        member_aca_months_list: list[int] = []
        medicare_person_months = 0
        any_59_5 = False
        any_65_plus = False
        for member, age in zip(cfg.household.members, ages, strict=True):
            # Fractional year-end age: Jan-Jun births reach 59.5 in the year they turn 59
            ye_age = Decimal(age) + Decimal(12 - member.birth_date.month) / TWELVE
            if ye_age >= PENALTY_FREE_AGE:
                any_59_5 = True
            if age < 65:
                member_aca_months_list.append(12)
            elif age == 65:
                any_65_plus = True
                aca_m = max(0, member.birth_date.month - 1)
                med_m = 12 - aca_m
                member_aca_months_list.append(aca_m)
                medicare_person_months += med_m
            else:
                any_65_plus = True
                member_aca_months_list.append(0)
                medicare_person_months += 12

        solve_inp = YearSolveInput(
            year=year,
            filing_status=cfg.household.filing_status,
            household_size=cfg.household.household_size,
            member_ages=ages,
            primary_age=primary_age,
            primary_separation_age=primary_sep_age,
            inflation_factor=inf_factor,
            medical_inflation_factor=med_inf_factor,
            target_spending_usd=total_spending,
            earned_ordinary_income_usd=earned_inc,
            gross_social_security_usd=gross_ss,
            net_rental_cash_flow_usd=rental_cf_usd,
            cash_treasury_interest_usd=cash_interest,
            taxable_qualified_dividends_usd=qual_divs,
            taxable_ordinary_dividends_usd=ord_divs,
            hsa_ca_taxable_income_usd=hsa_ca_income,
            schedule_e_net_fed_usd=sched_e_fed,
            schedule_e_net_ca_usd=sched_e_ca,
            sec988_ordinary_fx_usd=sec988_total,
            extra_ltcg_usd=home_sale_taxable_gain,
            foreign_taxable_income_usd=max(ZERO, sched_e_fed),
            foreign_income_tax_paid_usd=foreign_tax_usd,
            prior_ftc_carryforward_usd=ftc_carryforward,
            mortgage_interest_paid_fed_usd=mort_int_fed,
            mortgage_interest_paid_ca_usd=mort_int_ca,
            property_tax_paid_usd=prop_tax,
            mandatory_rmd_usd=total_rmd,
            mandatory_sepp_usd=sepp_due,
            magi_two_years_ago_usd=magi_history.get(year - 2, ZERO),
            aca_config=aca_cfg,
            strategy=cfg.retirement_strategy,
            lot_strategy=effective_lot_strategy,
            rule_of_55_account_eligible=rule55_account_eligible,
            cash_buffer_floor_usd=(
                quantize_cents(total_spending * Decimal(cash_buffer_months) / TWELVE)
                if cash_buffer_months > 0
                else ZERO
            ),
            member_aca_months=tuple(member_aca_months_list),
            medicare_person_months=medicare_person_months,
            any_member_59_5=any_59_5,
            any_member_65_plus=any_65_plus,
            state_code=cfg.household.state,
            custom_state_effective_rate=cfg.household.custom_state_effective_rate,
            local_tax_rate=cfg.household.local_tax_rate,
            fica_tax_usd=inc_summary.fica_tax_usd,
            tax_free_income_usd=inc_summary.tax_free_income_usd,
            pension_income_usd=inc_summary.pension_income_usd,
        )

        solved = solve_retirement_year(solve_inp, portfolio)
        ftc_carryforward = solved.tax_result.federal_ftc_new_carryforward
        # H9: Store IRMAA MAGI (Federal AGI + tax-exempt muni interest) for 2-year lookback
        magi_history[year] = solved.tax_result.irmaa_magi

        # 7. Grow ending portfolio balances for next year
        portfolio = _grow_portfolio(
            solved.ending_portfolio,
            cash_return=ZERO,  # Cash yield already paid as cash_interest above
            taxable_price_return=taxable_price_ret,
            trad_return=trad_ret,
            roth_return=roth_ret,
            hsa_return=hsa_ret,
        )

        ending_port_usd = portfolio.total_portfolio_usd
        home_equity = quantize_cents(max(ZERO, home_value - mort_bal_end))
        net_worth = quantize_cents(
            ending_port_usd + home_equity + foreign_rental_equity_usd + generic_re_equity
        )

        rows.append(
            LedgerYearRow(
                year=year,
                member_ages=ages,
                inflation_factor=inf_factor,
                is_retired=is_retired,
                essential_non_housing_usd=ess_non_house,
                discretionary_non_housing_usd=disc_non_house,
                primary_housing_outflow_usd=housing_outflow,
                total_spending_usd=total_spending,
                primary_mortgage_balance_usd=quantize_cents(mort_bal_end + generic_re_debt),
                foreign_rental_net_cf_usd=rental_cf_usd,
                foreign_rental_sched_e_fed_usd=sched_e_fed,
                foreign_rental_sched_e_ca_usd=sched_e_ca,
                foreign_rental_pal_fed_usd=pal_fed_end,
                foreign_rental_pal_ca_usd=pal_ca_end,
                sec988_fx_gain_loss_usd=sec988_total,
                sec988_warnings=tuple(sec988_warns),
                solve_result=solved,
                starting_portfolio_usd=starting_port_usd,
                ending_portfolio_usd=ending_port_usd,
                ending_home_equity_usd=home_equity,
                ending_net_worth_usd=net_worth,
                home_sale_net_proceeds_usd=home_sale_proceeds,
                home_sale_taxable_gain_usd=home_sale_taxable_gain,
                work_expenses_usd=work_exp,
                dated_expenses_usd=dated_exp,
                ending_foreign_rental_equity_usd=foreign_rental_equity_usd,
            )
        )

        inf_factor = inf_factor * (ONE + cpi)
        med_inf_factor = med_inf_factor * (ONE + med_cpi)

    return DeterministicResult(
        rows=tuple(rows),
        total_shortfall_usd=quantize_cents(sum((r.solve_result.shortfall_usd for r in rows), ZERO)),
        years_with_aca_cliff=sum(1 for r in rows if r.solve_result.aca_result.hit_400_fpl_cliff),
        total_fed_tax_usd=quantize_cents(
            sum((r.solve_result.tax_result.federal_total_tax for r in rows), ZERO)
        ),
        total_ca_tax_usd=quantize_cents(
            sum((r.solve_result.tax_result.ca_total_tax for r in rows), ZERO)
        ),
        total_aca_premiums_usd=quantize_cents(
            sum((r.solve_result.aca_result.net_premium_annual_usd for r in rows), ZERO)
        ),
        ending_portfolio_usd=rows[-1].ending_portfolio_usd if rows else ZERO,
        ending_net_worth_usd=rows[-1].ending_net_worth_usd if rows else ZERO,
    )


def compare_mortgage_payoff_scenarios(
    cfg: CentsibilityConfig,
    *,
    initial_balances: Mapping[str, Decimal] | None = None,
    initial_lots: tuple[TaxableLotState, ...] | None = None,
    spending_profile: NonHousingSpendingProfile | None = None,
    pre_retirement_earned_income_usd: Decimal = ZERO,
    candidate_payoff_years: list[int] | None = None,
    enhanced_8_5_override: bool | None = None,
    lot_strategy_override: LotSelectionStrategy | None = None,
    cash_buffer_months: int = 0,
) -> MortgagePayoffComparison:
    """Compare 'Keep Mortgage' vs. paying off the primary CA mortgage early on candidate years."""
    keep_res = run_deterministic_simulation(
        cfg,
        initial_balances=initial_balances,
        initial_lots=initial_lots,
        spending_profile=spending_profile,
        pre_retirement_earned_income_usd=pre_retirement_earned_income_usd,
        primary_payoff_year=None,
        enhanced_8_5_override=enhanced_8_5_override,
        lot_strategy_override=lot_strategy_override,
        cash_buffer_months=cash_buffer_months,
    )
    keep_summary = MortgagePayoffScenarioSummary(
        label="Keep Mortgage (Scheduled Payoff)",
        payoff_year=None,
        payoff_year_extra_tax_and_aca_usd=ZERO,
        post_payoff_annual_housing_savings_usd=ZERO,
        ending_portfolio_usd=keep_res.ending_portfolio_usd,
        ending_net_worth_usd=keep_res.ending_net_worth_usd,
        net_worth_delta_vs_keep_usd=ZERO,
        years_with_aca_cliff=keep_res.years_with_aca_cliff,
        total_shortfall_usd=keep_res.total_shortfall_usd,
        result=keep_res,
    )

    arm_reset_year: int | None = None
    if (
        cfg.primary_residence_ca is not None
        and cfg.primary_residence_ca.mortgage.is_arm
        and cfg.primary_residence_ca.mortgage.arm_reset_date is not None
    ):
        arm_reset_year = cfg.primary_residence_ca.mortgage.arm_reset_date.year

    if candidate_payoff_years is not None:
        years = sorted(set(candidate_payoff_years))
    elif cfg.primary_residence_ca is not None:
        home = cfg.primary_residence_ca
        start_yr = cfg.simulation_assumptions.start_year
        sched_payoff_yr = home.mortgage.payoff_date.year
        cand_dates = home.payoff_comparison.candidate_payoff_dates
        year_set: set[int] = {d.year for d in cand_dates}
        if not year_set:
            # Smart automatic defaults when user hasn't entered explicit candidate payoff dates
            year_set.update({start_yr, start_yr + 2, start_yr + 5, start_yr + 10})
            if arm_reset_year is not None:
                year_set.add(arm_reset_year)
                if arm_reset_year - 1 >= start_yr:
                    year_set.add(arm_reset_year - 1)
        elif arm_reset_year is not None:
            year_set.add(arm_reset_year)
        years = sorted(y for y in year_set if start_yr <= y < sched_payoff_yr)
    else:
        years = []

    keep_by_year = {r.year: r for r in keep_res.rows}
    early_summaries: list[MortgagePayoffScenarioSummary] = []

    for py in years:
        payoff_res = run_deterministic_simulation(
            cfg,
            initial_balances=initial_balances,
            initial_lots=initial_lots,
            spending_profile=spending_profile,
            pre_retirement_earned_income_usd=pre_retirement_earned_income_usd,
            primary_payoff_year=py,
            enhanced_8_5_override=enhanced_8_5_override,
            lot_strategy_override=lot_strategy_override,
            cash_buffer_months=cash_buffer_months,
        )
        payoff_by_year = {r.year: r for r in payoff_res.rows}
        if py in payoff_by_year and py in keep_by_year:
            p_row = payoff_by_year[py]
            k_row = keep_by_year[py]
            extra_tax_aca = quantize_cents(
                (
                    p_row.solve_result.tax_result.total_tax_penalties_and_irmaa
                    + p_row.solve_result.aca_result.net_premium_annual_usd
                )
                - (
                    k_row.solve_result.tax_result.total_tax_penalties_and_irmaa
                    + k_row.solve_result.aca_result.net_premium_annual_usd
                )
            )
        else:
            extra_tax_aca = ZERO

        next_yr = py + 1
        if next_yr in payoff_by_year and next_yr in keep_by_year:
            post_savings = quantize_cents(
                keep_by_year[next_yr].primary_housing_outflow_usd
                - payoff_by_year[next_yr].primary_housing_outflow_usd
            )
        else:
            post_savings = ZERO

        label = (
            f"Pay Off Mortgage in {py} (ARM Reset Year)"
            if (arm_reset_year is not None and py == arm_reset_year)
            else f"Pay Off Mortgage in {py}"
        )
        early_summaries.append(
            MortgagePayoffScenarioSummary(
                label=label,
                payoff_year=py,
                payoff_year_extra_tax_and_aca_usd=extra_tax_aca,
                post_payoff_annual_housing_savings_usd=post_savings,
                ending_portfolio_usd=payoff_res.ending_portfolio_usd,
                ending_net_worth_usd=payoff_res.ending_net_worth_usd,
                net_worth_delta_vs_keep_usd=quantize_cents(
                    payoff_res.ending_net_worth_usd - keep_res.ending_net_worth_usd
                ),
                years_with_aca_cliff=payoff_res.years_with_aca_cliff,
                total_shortfall_usd=payoff_res.total_shortfall_usd,
                result=payoff_res,
            )
        )

    return MortgagePayoffComparison(
        keep_mortgage=keep_summary,
        early_payoff_scenarios=tuple(early_summaries),
    )
