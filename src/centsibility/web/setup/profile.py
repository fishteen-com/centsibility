"""Setup Module 1 routes: Household, Social Security, Covered CA/ACA, and Simulation Assumptions."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from centsibility.config import (
    AcaCoveredCaConfig,
    AcaOopConfig,
    FilingStatus,
    ForeignRentalPropertyConfig,
    GuardrailsConfig,
    HouseholdConfig,
    HouseholdMemberConfig,
    IncomeStreamConfig,
    IncomeStreamType,
    IncomeTaxTreatment,
    MonteCarloConfig,
    RetirementStrategyConfig,
    SeppMethod,
    SimulationAssumptionsConfig,
    SocialSecurityConfig,
    WithdrawalOrderConfig,
)
from centsibility.domain.state_taxes import (
    get_state_profile,
    list_supported_states,
    load_state_tax_profiles,
)
from centsibility.money import ZERO
from centsibility.storage.models import ProfileState
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.forms import (
    fbool,
    format_validation_error,
    fstr,
    parse_date,
    parse_dec,
    parse_int,
    parse_pct,
    set_flash,
    slugify,
)
from centsibility.web.templating import templates

router = APIRouter()


def _default_aca_config() -> AcaCoveredCaConfig:
    return AcaCoveredCaConfig(
        enabled=True,
        benchmark_silver_monthly_age40_usd=Decimal("540.00"),
        medical_inflation_spread_over_cpi=Decimal("0.020"),
        enhanced_8_5_cap_enabled=False,
        target_fpl_ceiling_pct=Decimal("3.90"),
        csr_enabled=True,
        estimated_oop_by_csr_tier_usd=AcaOopConfig(
            csr_94=Decimal("1200.00"),
            csr_87=Decimal("2800.00"),
            csr_73=Decimal("5400.00"),
            silver_standard=Decimal("8200.00"),
        ),
    )


def _default_strategy_config() -> RetirementStrategyConfig:
    return RetirementStrategyConfig(
        withdrawal_order=WithdrawalOrderConfig(
            pre_59_5_magi_fill=["taxable_gains", "roth_conversion"],
            pre_59_5_zero_magi_cash=[
                "cash_treasury",
                "taxable_basis",
                "roth_contributions",
                "seasoned_roth_conversions",
            ],
            post_59_5_priority=[
                "rmd_mandatory",
                "cash_treasury",
                "taxable_brokerage",
                "traditional",
                "roth",
                "hsa",
            ],
        ),
        enable_roth_conversion_ladder=True,
        roth_ladder_max_marginal_fed_rate=Decimal("0.12"),
        enable_rule_of_55=False,
        enable_72t_sepp=False,
        sepp_method=SeppMethod.FIXED_AMORTIZATION,
        guardrails=GuardrailsConfig(
            method="guyton_klinger",
            initial_withdrawal_rate=Decimal("0.040"),
            upper_guardrail_factor=Decimal("1.20"),
            lower_guardrail_factor=Decimal("0.80"),
            adjustment_pct=Decimal("0.10"),
            respect_essential_floor=True,
        ),
    )


def _default_simulation_config() -> SimulationAssumptionsConfig:
    return SimulationAssumptionsConfig(
        start_year=max(date.today().year + 1, 2026),
        cpi_annual=Decimal("0.025"),
        expected_returns_nominal={
            "us_equity": Decimal("0.075"),
            "intl_equity": Decimal("0.070"),
            "bonds": Decimal("0.042"),
            "cash_treasury": Decimal("0.035"),
        },
        monte_carlo=MonteCarloConfig(
            paths=10_000,
            seed=42,
            enable_fx_volatility=True,
            volatilities={
                "us_equity": Decimal("0.16"),
                "intl_equity": Decimal("0.18"),
                "bonds": Decimal("0.06"),
                "cpi": Decimal("0.015"),
            },
        ),
    )


@router.get("/profile", response_class=HTMLResponse)
def setup_profile_view(
    request: Request,
    store: StoreDep,
    edit_rental: str | None = None,
    edit_income: str | None = None,
) -> Response:
    profile = store.get_profile()
    progress = store.get_setup_progress()

    editing_rental: ForeignRentalPropertyConfig | None = None
    if profile and edit_rental:
        for rental in profile.foreign_rental_properties:
            if rental.id == edit_rental:
                editing_rental = rental
                break

    editing_income: IncomeStreamConfig | None = None
    if profile and edit_income:
        for st in profile.income_streams:
            if st.id == edit_income:
                editing_income = st
                break

    current_state_code = profile.household.state.upper() if profile else ""
    state_profile = get_state_profile(current_state_code) if current_state_code else None
    all_profiles = load_state_tax_profiles()
    state_meta = {
        code: {
            "name": p.name,
            "mode": p.mode.value,
            "flat_rate": str(p.flat_rate),
            "medicaid_expansion": p.medicaid_expansion,
            "hsa_conforming": p.hsa_conforming,
            "exempts_ss": p.exempts_social_security,
            "exempts_ret": p.exempts_retirement_distributions,
        }
        for code, p in all_profiles.items()
    }
    member_ids = [m.id for m in profile.household.members] if profile else ["primary"]

    ctx = {
        "active_tab": "profile",
        "progress": progress,
        "profile": profile,
        "aca": profile.aca_covered_ca if profile else _default_aca_config(),
        "strategy": profile.retirement_strategy if profile else _default_strategy_config(),
        "sim": profile.simulation_assumptions if profile else _default_simulation_config(),
        "editing_rental": editing_rental,
        "editing_income": editing_income,
        "income_streams": profile.income_streams if profile else [],
        "income_stream_types": list(IncomeStreamType),
        "income_tax_treatments": list(IncomeTaxTreatment),
        "member_ids": member_ids,
        "supported_states": list_supported_states(),
        "state_profile": state_profile,
        "state_meta": state_meta,
        "filing_statuses": list(FilingStatus),
        "sepp_methods": list(SeppMethod),
    }
    return templates.TemplateResponse(request, "setup_profile.html", ctx)


@router.post("/profile/household")
async def save_household(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_profile()

    try:
        filing_status = FilingStatus(fstr(form, "filing_status", "mfj"))
        state = fstr(form, "state", "CA").upper()
        ca_rating_area = parse_int(fstr(form, "ca_rating_area", "7"), "CA Rating Area")
        household_size = parse_int(fstr(form, "household_size", "2"), "Household Size")

        members: list[HouseholdMemberConfig] = []
        if existing is not None and not fstr(form, "m1_birth_date"):
            # Updating household metadata only while keeping existing members
            members = list(existing.household.members)
        else:
            # Parse Member 1 (required) and optional Member 2 (required for MFJ)
            for idx, default_id in ((1, "primary"), (2, "spouse")):
                birth_raw = fstr(form, f"m{idx}_birth_date")
                ret_raw = fstr(form, f"m{idx}_retirement_date")
                if idx == 2 and not birth_raw and not ret_raw:
                    continue
                m_id = fstr(form, f"m{idx}_id", default_id) or default_id
                b_date = parse_date(birth_raw, f"Member {idx} Birth Date")
                r_date = parse_date(ret_raw, f"Member {idx} Retirement Date")
                assert b_date is not None and r_date is not None
                members.append(
                    HouseholdMemberConfig(
                        id=m_id,
                        birth_date=b_date,
                        retirement_date=r_date,
                        life_expectancy_age=parse_int(
                            fstr(form, f"m{idx}_life_expectancy", "95"),
                            f"Member {idx} Life Expectancy",
                        ),
                        social_security=SocialSecurityConfig(
                            eligible=fbool(form, f"m{idx}_ss_eligible"),
                            claiming_age=parse_int(
                                fstr(form, f"m{idx}_ss_claiming_age", "67"),
                                f"Member {idx} SS Claiming Age",
                            ),
                            pia_monthly_usd=parse_dec(
                                fstr(form, f"m{idx}_ss_pia", "0"),
                                f"Member {idx} SS Monthly PIA",
                                default=ZERO,
                            ),
                        ),
                        form_8606_nondeductible_basis_usd=parse_dec(
                            fstr(form, f"m{idx}_form_8606_basis", "0"),
                            f"Member {idx} Form 8606 Basis",
                            default=ZERO,
                        ),
                    )
                )
            # Preserve any additional members beyond first two if already stored
            if existing is not None and len(existing.household.members) > 2:
                existing_ids = {m.id for m in members}
                for extra in existing.household.members[2:]:
                    if extra.id not in existing_ids:
                        members.append(extra)

        prior_yr_magi_raw = fstr(form, "prior_year_magi_usd")
        two_yr_magi_raw = fstr(form, "two_years_ago_magi_usd")
        if prior_yr_magi_raw:
            prior_yr_magi = parse_dec(prior_yr_magi_raw, "Prior Year MAGI")
        elif existing is not None and "prior_year_magi_usd" not in form:
            prior_yr_magi = existing.household.prior_year_magi_usd
        else:
            prior_yr_magi = ZERO
        if two_yr_magi_raw:
            two_yr_magi = parse_dec(two_yr_magi_raw, "Two Years Ago MAGI")
        elif existing is not None and "two_years_ago_magi_usd" not in form:
            two_yr_magi = existing.household.two_years_ago_magi_usd
        else:
            two_yr_magi = ZERO

        local_rate_raw = fstr(form, "local_tax_rate_pct")
        local_rate = (
            parse_pct(local_rate_raw, "Local / City Tax Rate %", default=ZERO)
            if local_rate_raw
            else (
                existing.household.local_tax_rate
                if (existing is not None and "local_tax_rate_pct" not in form)
                else ZERO
            )
        )
        custom_rate_raw = fstr(form, "custom_state_effective_rate_pct")
        custom_rate = (
            parse_pct(custom_rate_raw, "Custom State Effective Rate %")
            if custom_rate_raw
            else (
                existing.household.custom_state_effective_rate
                if (existing is not None and "custom_state_effective_rate_pct" not in form)
                else None
            )
        )

        household = HouseholdConfig(
            filing_status=filing_status,
            state=state,
            ca_rating_area=ca_rating_area,
            household_size=household_size,
            members=members,
            prior_year_magi_usd=prior_yr_magi,
            two_years_ago_magi_usd=two_yr_magi,
            local_tax_rate=local_rate,
            custom_state_effective_rate=custom_rate,
        )

        new_profile = ProfileState(
            household=household,
            primary_residence_ca=existing.primary_residence_ca if existing else None,
            foreign_rental_properties=(
                list(existing.foreign_rental_properties) if existing else []
            ),
            properties=list(existing.properties) if existing else [],
            income_streams=list(existing.income_streams) if existing else [],
            aca_covered_ca=existing.aca_covered_ca if existing else _default_aca_config(),
            retirement_strategy=(
                existing.retirement_strategy if existing else _default_strategy_config()
            ),
            simulation_assumptions=(
                existing.simulation_assumptions if existing else _default_simulation_config()
            ),
        )
        store.save_profile(new_profile)
        set_flash(request, ok="Saved Household & Social Security settings.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Household validation error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/profile", status_code=303)


@router.post("/profile/income/save")
async def save_income_stream(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_profile()
    if existing is None:
        set_flash(
            request, err="Save Household & Social Security first before adding Income Streams."
        )
        return RedirectResponse("/setup/profile#household", status_code=303)

    try:
        name = fstr(form, "income_name")
        if not name:
            raise ValueError("Income Stream Name is required")
        stream_id = fstr(form, "stream_id") or slugify(name, prefix="inc")
        start_raw = fstr(form, "start_year")
        end_raw = fstr(form, "end_year")
        owner_raw = fstr(form, "owner_id")

        stream = IncomeStreamConfig(
            id=stream_id,
            name=name,
            enabled=fbool(form, "enabled") if "enabled" in form else True,
            owner_id=owner_raw or None,
            stream_type=IncomeStreamType(fstr(form, "stream_type", "w2_salary")),
            tax_treatment=IncomeTaxTreatment(fstr(form, "tax_treatment", "ordinary")),
            annual_amount_usd=parse_dec(
                fstr(form, "annual_amount_usd", "0"), "Annual Amount (USD)"
            ),
            annual_growth_rate=parse_pct(
                fstr(form, "annual_growth_pct", "2.5"), "Annual Growth %", default=Decimal("0.025")
            ),
            inflate_with_cpi=fbool(form, "inflate_with_cpi"),
            start_year=parse_int(start_raw, "Start Year") if start_raw else None,
            end_year=parse_int(end_raw, "End Year") if end_raw else None,
            end_at_retirement=fbool(form, "end_at_retirement"),
            pretax_401k_contribution_usd=parse_dec(
                fstr(form, "pretax_401k_usd", "0"), "Pre-Tax 401(k) Contribution", default=ZERO
            ),
            roth_contribution_usd=parse_dec(
                fstr(form, "roth_contrib_usd", "0"), "Roth Contribution", default=ZERO
            ),
            hsa_contribution_usd=parse_dec(
                fstr(form, "hsa_contrib_usd", "0"), "HSA Contribution", default=ZERO
            ),
            employer_match_usd=parse_dec(
                fstr(form, "employer_match_usd", "0"), "Employer Match", default=ZERO
            ),
        )
        updated = [s for s in existing.income_streams if s.id != stream.id]
        updated.append(stream)
        store.save_profile(existing.model_copy(update={"income_streams": updated}))
        set_flash(request, ok=f"Saved income stream '{stream.name}'.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Income stream error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/profile#income", status_code=303)


@router.post("/profile/income/{stream_id}/delete")
async def delete_income_stream_form(
    request: Request, stream_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    existing = store.get_profile()
    if existing is not None:
        updated = [s for s in existing.income_streams if s.id != stream_id]
        store.save_profile(existing.model_copy(update={"income_streams": updated}))
        set_flash(request, ok="Deleted income stream.")
    return RedirectResponse("/setup/profile#income", status_code=303)


@router.post("/profile/aca")
async def save_aca(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_profile()
    if existing is None:
        set_flash(request, err="Save Household & Social Security first before saving ACA.")
        return RedirectResponse("/setup/profile", status_code=303)

    try:
        emp_cov_raw = fstr(form, "employer_coverage_until_year")
        emp_cov_yr = parse_int(emp_cov_raw, "Employer Coverage Until Year") if emp_cov_raw else None
        aca = AcaCoveredCaConfig(
            enabled=fbool(form, "aca_enabled"),
            employer_coverage_until_year=emp_cov_yr,
            benchmark_silver_monthly_age40_usd=parse_dec(
                fstr(form, "benchmark_silver_age40", "540"), "Age-40 Silver Benchmark"
            ),
            medical_inflation_spread_over_cpi=parse_pct(
                fstr(form, "medical_spread_pct", "2.0"), "Medical Inflation Spread %"
            ),
            enhanced_8_5_cap_enabled=fbool(form, "enhanced_8_5_cap_enabled"),
            target_fpl_ceiling_pct=parse_pct(
                fstr(form, "target_fpl_ceiling_pct", "390"), "Target FPL Ceiling %"
            ),
            csr_enabled=fbool(form, "csr_enabled"),
            estimated_oop_by_csr_tier_usd=AcaOopConfig(
                csr_94=parse_dec(fstr(form, "oop_csr_94", "1200"), "CSR 94% OOP"),
                csr_87=parse_dec(fstr(form, "oop_csr_87", "2800"), "CSR 87% OOP"),
                csr_73=parse_dec(fstr(form, "oop_csr_73", "5400"), "CSR 73% OOP"),
                silver_standard=parse_dec(
                    fstr(form, "oop_silver_standard", "8200"), "Standard Silver OOP"
                ),
            ),
        )
        store.save_profile(existing.model_copy(update={"aca_covered_ca": aca}))
        set_flash(request, ok="Saved Covered California / ACA settings.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"ACA validation error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/profile", status_code=303)


@router.post("/profile/assumptions")
async def save_assumptions(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_profile()
    if existing is None:
        set_flash(request, err="Save Household & Social Security first before saving Assumptions.")
        return RedirectResponse("/setup/profile", status_code=303)

    try:
        strategy = RetirementStrategyConfig(
            withdrawal_order=existing.retirement_strategy.withdrawal_order,
            enable_roth_conversion_ladder=fbool(form, "enable_roth_conversion_ladder"),
            roth_ladder_max_marginal_fed_rate=parse_pct(
                fstr(form, "roth_ladder_max_fed_pct", "12"), "Roth Max Marginal Fed Rate %"
            ),
            enable_rule_of_55=fbool(form, "enable_rule_of_55"),
            enable_72t_sepp=fbool(form, "enable_72t_sepp"),
            sepp_method=SeppMethod(fstr(form, "sepp_method", "fixed_amortization")),
            guardrails=GuardrailsConfig(
                method="guyton_klinger",
                initial_withdrawal_rate=parse_pct(
                    fstr(form, "initial_wr_pct", "4.0"), "Initial Withdrawal Rate %"
                ),
                upper_guardrail_factor=parse_pct(
                    fstr(form, "upper_guardrail_pct", "120"), "Upper Guardrail %"
                ),
                lower_guardrail_factor=parse_pct(
                    fstr(form, "lower_guardrail_pct", "80"), "Lower Guardrail %"
                ),
                adjustment_pct=parse_pct(
                    fstr(form, "guardrail_adj_pct", "10"), "Guardrail Adjustment %"
                ),
                respect_essential_floor=fbool(form, "respect_essential_floor"),
            ),
        )

        sim = SimulationAssumptionsConfig(
            start_year=parse_int(fstr(form, "start_year", "2027"), "Start Year"),
            cpi_annual=parse_pct(fstr(form, "cpi_annual_pct", "2.5"), "Annual CPI %"),
            expected_returns_nominal={
                "us_equity": parse_pct(fstr(form, "ret_us_equity_pct", "7.5"), "US Equity %"),
                "intl_equity": parse_pct(fstr(form, "ret_intl_equity_pct", "7.0"), "Intl Equity %"),
                "bonds": parse_pct(fstr(form, "ret_bonds_pct", "4.2"), "Bonds %"),
                "cash_treasury": parse_pct(fstr(form, "ret_cash_pct", "3.5"), "Cash/Treasury %"),
            },
            monte_carlo=MonteCarloConfig(
                paths=parse_int(fstr(form, "mc_paths", "10000"), "Monte Carlo Paths"),
                seed=parse_int(fstr(form, "mc_seed", "42"), "Monte Carlo Seed"),
                enable_fx_volatility=fbool(form, "mc_enable_fx_volatility"),
                volatilities={
                    "us_equity": parse_pct(
                        fstr(form, "vol_us_equity_pct", "16"), "US Equity Vol %"
                    ),
                    "intl_equity": parse_pct(
                        fstr(form, "vol_intl_equity_pct", "18"), "Intl Equity Vol %"
                    ),
                    "bonds": parse_pct(fstr(form, "vol_bonds_pct", "6"), "Bonds Vol %"),
                    "cpi": parse_pct(fstr(form, "vol_cpi_pct", "1.5"), "CPI Vol %"),
                },
            ),
        )

        store.save_profile(
            existing.model_copy(
                update={"retirement_strategy": strategy, "simulation_assumptions": sim}
            )
        )
        set_flash(request, ok="Saved Retirement Strategy & Simulation Assumptions.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Assumptions error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/profile", status_code=303)
