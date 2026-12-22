"""Setup Module 1B routes: California Primary Residence, HELOC, and Foreign Rentals."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from centsibility.config import (
    TCJA_ADS_EFFECTIVE_DATE,
    CapitalImprovementConfig,
    CaPropertyTaxConfig,
    ForeignCarryforwardsConfig,
    ForeignMortgageConfig,
    ForeignRentalOpsConfig,
    ForeignRentalPropertyConfig,
    FxAssumptionsConfig,
    GenericPropertyTaxConfig,
    InflationCurve,
    InsuranceMaintenanceConfig,
    LoanType,
    PayoffComparisonConfig,
    PrimaryHelocConfig,
    PrimaryMortgageConfig,
    PrimaryResidenceCaConfig,
    PropertyLoanConfig,
    PropertyType,
    RealEstatePropertyConfig,
    RentalOperationsConfig,
)
from centsibility.domain.state_taxes import list_supported_states
from centsibility.money import ONE, ZERO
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


@router.get("/real-estate", response_class=HTMLResponse)
def setup_real_estate_view(
    request: Request,
    store: StoreDep,
    edit_rental: str | None = None,
    edit_prop: str | None = None,
) -> Response:
    profile = store.get_profile()
    progress = store.get_setup_progress()

    editing_rental: ForeignRentalPropertyConfig | None = None
    if profile and edit_rental:
        for rental in profile.foreign_rental_properties:
            if rental.id == edit_rental:
                editing_rental = rental
                break

    editing_prop: RealEstatePropertyConfig | None = None
    if profile and edit_prop:
        for prop in profile.properties:
            if prop.id == edit_prop:
                editing_prop = prop
                break

    ctx = {
        "active_tab": "real_estate",
        "progress": progress,
        "profile": profile,
        "editing_rental": editing_rental,
        "editing_prop": editing_prop,
        "properties": profile.properties if profile else [],
        "property_types": list(PropertyType),
        "loan_types": list(LoanType),
        "supported_states": list_supported_states(),
    }
    return templates.TemplateResponse(request, "setup_real_estate.html", ctx)


@router.post("/real-estate/home")
@router.post("/profile/home")
async def save_primary_home(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_profile()
    if existing is None:
        set_flash(request, err="Save Household & Social Security first before adding CA Home.")
        return RedirectResponse("/setup/real-estate#home", status_code=303)

    try:
        enabled = fbool(form, "home_enabled")
        if not enabled:
            updated = existing.model_copy(update={"primary_residence_ca": None})
            store.save_profile(updated)
            set_flash(request, ok="Primary Residence (CA) disabled.")
            return RedirectResponse("/setup/real-estate#home", status_code=303)

        p_date = parse_date(fstr(form, "purchase_date"), "Home Purchase Date")
        orig_date = parse_date(
            fstr(form, "origination_date") or fstr(form, "purchase_date"),
            "Mortgage Origination Date",
        )
        payoff_date = parse_date(fstr(form, "payoff_date"), "Mortgage Payoff Date")
        assert p_date is not None and orig_date is not None and payoff_date is not None

        cand_dates_raw = fstr(form, "candidate_payoff_dates")
        cand_dates: list[date] = []
        for token in cand_dates_raw.split(","):
            t = token.strip()
            if t:
                parsed_d = parse_date(t, "Candidate Payoff Date")
                assert parsed_d is not None
                cand_dates.append(parsed_d)

        preserved_heloc = (
            existing.primary_residence_ca.heloc
            if existing.primary_residence_ca is not None
            else None
        )
        was_arm = bool(
            existing.primary_residence_ca is not None
            and existing.primary_residence_ca.mortgage.is_arm
        )
        is_arm = fbool(form, "is_arm")
        arm_reset_date = parse_date(
            fstr(form, "arm_reset_date"), "ARM Reset Date", allow_blank=True
        )
        arm_post_rate_raw = fstr(form, "arm_post_reset_rate_pct")
        arm_post_rate = (
            parse_pct(arm_post_rate_raw, "ARM Post-Reset Rate %") if arm_post_rate_raw else None
        )
        arm_init_cap_raw = fstr(form, "arm_initial_cap_pct")
        arm_init_cap = (
            parse_pct(arm_init_cap_raw, "ARM Initial Cap %") if arm_init_cap_raw else None
        )
        arm_per_cap_raw = fstr(form, "arm_periodic_cap_pct")
        arm_per_cap = parse_pct(arm_per_cap_raw, "ARM Periodic Cap %") if arm_per_cap_raw else None
        arm_life_cap_raw = fstr(form, "arm_lifetime_cap_pct")
        arm_life_cap = (
            parse_pct(arm_life_cap_raw, "ARM Lifetime Cap %") if arm_life_cap_raw else None
        )
        arm_floor_raw = fstr(form, "arm_floor_rate_pct")
        arm_floor = parse_pct(arm_floor_raw, "ARM Floor Rate %") if arm_floor_raw else None
        arm_interval = parse_int(
            fstr(form, "arm_reset_interval_months", "12"),
            "ARM Reset Interval (Months)",
            default=12,
        )
        entered_arm_fields = any(
            v is not None
            for v in (
                arm_reset_date,
                arm_post_rate,
                arm_init_cap,
                arm_per_cap,
                arm_life_cap,
                arm_floor,
            )
        )
        auto_enabled_arm = False
        if not is_arm and not was_arm and entered_arm_fields:
            if arm_reset_date is not None and arm_post_rate is not None:
                is_arm = True
                auto_enabled_arm = True
            else:
                raise ValueError(
                    "ARM settings require both ARM Rate Reset Date and Modeled Post-Reset Rate % "
                    "(and check 'Adjustable-Rate Mortgage (ARM)')."
                )
        if is_arm and (arm_reset_date is None or arm_post_rate is None):
            raise ValueError("ARM mortgage requires both ARM Reset Date and Post-Reset Rate %")

        home_appr_raw = fstr(form, "home_appreciation_pct")
        home_appr = parse_pct(home_appr_raw, "Home Appreciation Rate %") if home_appr_raw else None
        disable_housing_inf = fbool(form, "disable_housing_inflation")
        prop13_cap = (
            ZERO
            if disable_housing_inf
            else parse_pct(
                fstr(form, "prop13_cap_pct", "2.0"), "Prop 13 Cap", default=Decimal("0.02")
            )
        )

        home = PrimaryResidenceCaConfig(
            enabled=True,
            purchase_date=p_date,
            purchase_price_usd=parse_dec(fstr(form, "purchase_price_usd"), "Purchase Price"),
            capital_improvements_usd=parse_dec(
                fstr(form, "capital_improvements_usd", "0"),
                "Capital Improvements",
                default=ZERO,
            ),
            current_market_value_usd=parse_dec(
                fstr(form, "current_market_value_usd"), "Current Market Value"
            ),
            home_appreciation_annual=home_appr,
            mortgage=PrimaryMortgageConfig(
                original_principal_usd=parse_dec(
                    fstr(form, "original_principal_usd"), "Original Principal"
                ),
                current_balance_usd=parse_dec(
                    fstr(form, "current_balance_usd"), "Current Mortgage Balance"
                ),
                interest_rate_annual=parse_pct(
                    fstr(form, "interest_rate_pct"), "Mortgage Interest Rate %"
                ),
                monthly_pi_usd=parse_dec(fstr(form, "monthly_pi_usd"), "Monthly P&I"),
                origination_date=orig_date,
                payoff_date=payoff_date,
                fed_deductible_debt_cap_usd=parse_dec(
                    fstr(form, "fed_debt_cap_usd", "750000"),
                    "Federal Debt Cap",
                    default=Decimal("750000.00"),
                ),
                ca_deductible_debt_cap_usd=parse_dec(
                    fstr(form, "ca_debt_cap_usd", "1000000"),
                    "CA Debt Cap",
                    default=Decimal("1000000.00"),
                ),
                is_arm=is_arm,
                arm_reset_date=arm_reset_date,
                arm_post_reset_rate_annual=arm_post_rate,
                arm_initial_cap=arm_init_cap,
                arm_periodic_cap=arm_per_cap,
                arm_lifetime_cap=arm_life_cap,
                arm_floor_rate=arm_floor,
                arm_reset_interval_months=arm_interval,
            ),
            heloc=preserved_heloc,
            property_tax=CaPropertyTaxConfig(
                current_assessed_value_usd=parse_dec(
                    fstr(form, "assessed_value_usd"), "Assessed Value"
                ),
                base_tax_rate=parse_pct(fstr(form, "base_tax_rate_pct", "1.1"), "Base Tax Rate"),
                prop13_annual_cap=prop13_cap,
                fixed_parcel_assessments_usd=parse_dec(
                    fstr(form, "parcel_assessments_usd", "0"),
                    "Parcel Assessments",
                    default=ZERO,
                ),
                assessments_inflation_curve=(
                    InflationCurve.FIXED if disable_housing_inf else InflationCurve.CPI
                ),
            ),
            insurance_and_maintenance=InsuranceMaintenanceConfig(
                annual_insurance_usd=parse_dec(
                    fstr(form, "annual_insurance_usd", "0"), "Annual Insurance", default=ZERO
                ),
                annual_maintenance_usd=parse_dec(
                    fstr(form, "annual_maintenance_usd", "0"), "Annual Maintenance", default=ZERO
                ),
                inflation_spread_over_cpi=parse_pct(
                    fstr(form, "ins_maint_spread_pct", "1.5"),
                    "Insurance/Maintenance Spread %",
                    default=Decimal("0.015"),
                ),
                inflate_with_cpi=not disable_housing_inf,
            ),
            payoff_comparison=PayoffComparisonConfig(
                enabled=bool(cand_dates),
                candidate_payoff_dates=cand_dates,
            ),
        )
        store.save_profile(existing.model_copy(update={"primary_residence_ca": home}))
        ok_msg = "Saved California Primary Residence settings."
        if auto_enabled_arm:
            ok_msg += " Enabled ARM automatically from your reset date and post-reset rate."
        set_flash(request, ok=ok_msg)
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Primary Residence error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/real-estate#home", status_code=303)


@router.post("/real-estate/heloc")
async def save_primary_heloc(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_profile()
    if existing is None or existing.primary_residence_ca is None:
        set_flash(
            request,
            err="Enable and save California Primary Residence first before adding a HELOC.",
        )
        return RedirectResponse("/setup/real-estate#heloc", status_code=303)

    try:
        enabled = fbool(form, "heloc_enabled")
        if not enabled:
            updated_home = existing.primary_residence_ca.model_copy(update={"heloc": None})
            store.save_profile(existing.model_copy(update={"primary_residence_ca": updated_home}))
            set_flash(request, ok="HELOC on Primary Residence disabled.")
            return RedirectResponse("/setup/real-estate#heloc", status_code=303)

        heloc = PrimaryHelocConfig(
            enabled=True,
            credit_limit_usd=parse_dec(
                fstr(form, "heloc_credit_limit_usd", "0"), "HELOC Credit Limit", default=ZERO
            ),
            current_balance_usd=parse_dec(
                fstr(form, "heloc_balance_usd", "0"), "HELOC Balance", default=ZERO
            ),
            interest_rate_annual=parse_pct(
                fstr(form, "heloc_rate_pct", "7.5"), "HELOC Interest Rate %"
            ),
            monthly_payment_usd=parse_dec(
                fstr(form, "heloc_monthly_payment_usd", "0"), "HELOC Monthly Payment", default=ZERO
            ),
            interest_only_until_date=parse_date(
                fstr(form, "heloc_io_until"), "HELOC Interest-Only End Date", allow_blank=True
            ),
            payoff_date=parse_date(
                fstr(form, "heloc_payoff_date"), "HELOC Payoff Date", allow_blank=True
            ),
            used_for_home_improvement=fbool(form, "heloc_home_improvement"),
        )
        updated_home = existing.primary_residence_ca.model_copy(update={"heloc": heloc})
        store.save_profile(existing.model_copy(update={"primary_residence_ca": updated_home}))
        set_flash(request, ok="Saved HELOC on Primary Residence.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"HELOC validation error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/real-estate#heloc", status_code=303)


@router.post("/real-estate/rentals/save")
@router.post("/profile/rentals/save")
async def save_foreign_rental(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_profile()
    if existing is None:
        set_flash(request, err="Save Household & Social Security first before adding rentals.")
        return RedirectResponse("/setup/real-estate#rentals", status_code=303)

    try:
        name = fstr(form, "rental_name")
        if not name:
            raise ValueError("Property Name is required")
        rental_id = fstr(form, "rental_id") or slugify(name, prefix="rental")
        placed_date = parse_date(fstr(form, "placed_in_service_date"), "Placed-in-Service Date")
        orig_date = parse_date(
            fstr(form, "mort_origination_date") or fstr(form, "placed_in_service_date"),
            "Foreign Mortgage Origination Date",
        )
        payoff_date = parse_date(fstr(form, "mort_payoff_date"), "Foreign Mortgage Payoff Date")
        assert placed_date is not None and orig_date is not None and payoff_date is not None

        currency = fstr(form, "native_currency", "EUR").upper()
        default_fed_ads = 30 if placed_date >= TCJA_ADS_EFFECTIVE_DATE else 40
        fed_ads = parse_int(fstr(form, "dep_years_fed", str(default_fed_ads)), "Federal ADS Years")
        ca_ads = parse_int(fstr(form, "dep_years_ca", "40"), "CA ADS Years")
        allow_custom_ads = fbool(form, "allow_custom_ads_years")

        existing_imps: list[CapitalImprovementConfig] = []
        for old_r in existing.foreign_rental_properties:
            if old_r.id == rental_id:
                existing_imps = list(old_r.capital_improvements)
                break

        rental = ForeignRentalPropertyConfig(
            id=rental_id,
            name=name,
            country_code=fstr(form, "country_code", "PT").upper(),
            native_currency=currency,
            placed_in_service_date=placed_date,
            depreciation_years_federal=fed_ads,
            depreciation_years_california=ca_ads,
            allow_custom_ads_years=allow_custom_ads,
            purchase_price_native=parse_dec(
                fstr(form, "purchase_price_native"), "Purchase Price (Native)"
            ),
            land_value_pct=parse_pct(fstr(form, "land_value_pct", "25"), "Land Value %"),
            closing_costs_capitalized_native=parse_dec(
                fstr(form, "closing_costs_native", "0"), "Closing Costs", default=ZERO
            ),
            acquisition_fx_usd_per_native=parse_dec(
                fstr(form, "acquisition_fx"), "Acquisition FX (USD per Native)"
            ),
            capital_improvements=existing_imps,
            mortgage=ForeignMortgageConfig(
                currency=currency,
                origination_date=orig_date,
                origination_fx_usd_per_native=parse_dec(
                    fstr(form, "mort_origination_fx") or fstr(form, "acquisition_fx"),
                    "Mortgage Origination FX",
                ),
                original_principal_native=parse_dec(
                    fstr(form, "mort_original_principal"), "Mortgage Original Principal"
                ),
                current_balance_native=parse_dec(
                    fstr(form, "mort_current_balance", "0"), "Mortgage Current Balance"
                ),
                interest_rate_annual=parse_pct(
                    fstr(form, "mort_interest_rate_pct", "3.0"), "Foreign Mortgage Rate %"
                ),
                monthly_pi_native=parse_dec(
                    fstr(form, "mort_monthly_pi", "0"), "Foreign Monthly P&I"
                ),
                payoff_date=payoff_date,
                sec988_warning_threshold_usd=parse_dec(
                    fstr(form, "sec988_threshold_usd", "500"),
                    "Sec 988 Threshold",
                    default=Decimal("500.00"),
                ),
            ),
            operations=ForeignRentalOpsConfig(
                monthly_gross_rent_native=parse_dec(
                    fstr(form, "monthly_gross_rent_native", "0"), "Monthly Gross Rent"
                ),
                vacancy_rate=parse_pct(fstr(form, "vacancy_rate_pct", "5"), "Vacancy Rate %"),
                annual_opex_native=parse_dec(
                    fstr(form, "annual_opex_native", "0"), "Annual OpEx", default=ZERO
                ),
                rent_inflation_native=parse_pct(
                    fstr(form, "rent_inflation_pct", "2.5"), "Rent Inflation %"
                ),
                opex_inflation_native=parse_pct(
                    fstr(form, "opex_inflation_pct", "3.0"), "OpEx Inflation %"
                ),
                foreign_income_tax_effective_rate=parse_pct(
                    fstr(form, "foreign_tax_rate_pct", "25"), "Foreign Tax Rate %"
                ),
            ),
            carryforwards_initial=ForeignCarryforwardsConfig(
                federal_pal_suspended_usd=parse_dec(
                    fstr(form, "fed_pal_usd", "0"), "Fed Suspended PAL", default=ZERO
                ),
                california_pal_suspended_usd=parse_dec(
                    fstr(form, "ca_pal_usd", "0"), "CA Suspended PAL", default=ZERO
                ),
                federal_ftc_carryforward_usd=parse_dec(
                    fstr(form, "fed_ftc_usd", "0"), "Fed FTC Carryforward", default=ZERO
                ),
            ),
            fx_assumptions=FxAssumptionsConfig(
                spot_usd_per_native=parse_dec(fstr(form, "fx_spot"), "Spot FX (USD per Native)"),
                annual_drift=parse_pct(fstr(form, "fx_drift_pct", "0"), "FX Drift %"),
                annual_volatility=parse_pct(fstr(form, "fx_vol_pct", "8"), "FX Volatility %"),
            ),
        )

        rentals = [r for r in existing.foreign_rental_properties if r.id != rental.id]
        rentals.append(rental)
        store.save_profile(existing.model_copy(update={"foreign_rental_properties": rentals}))
        set_flash(request, ok=f"Saved foreign rental property '{rental.name}'.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Foreign rental error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/real-estate#rentals", status_code=303)


@router.post("/real-estate/rentals/{rental_id}/delete")
@router.post("/profile/rentals/{rental_id}/delete")
async def delete_foreign_rental(
    request: Request, rental_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    existing = store.get_profile()
    if existing is not None:
        kept = [r for r in existing.foreign_rental_properties if r.id != rental_id]
        store.save_profile(existing.model_copy(update={"foreign_rental_properties": kept}))
        set_flash(request, ok="Removed foreign rental property.")
    return RedirectResponse("/setup/real-estate#rentals", status_code=303)


@router.post("/real-estate/properties/save")
async def save_generic_property(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    existing = store.get_profile()
    if existing is None:
        set_flash(request, err="Save Household & Social Security first before adding Properties.")
        return RedirectResponse("/setup/real-estate#properties", status_code=303)

    try:
        name = fstr(form, "prop_name")
        if not name:
            raise ValueError("Property Name is required")
        prop_id = fstr(form, "prop_id") or slugify(name, prefix="prop")
        prev = next((p for p in existing.properties if p.id == prop_id), None)
        prop_type = PropertyType(fstr(form, "property_type", "primary_residence"))
        p_date = parse_date(fstr(form, "prop_purchase_date"), "Purchase Date")
        assert p_date is not None

        currency = fstr(form, "prop_currency", "USD").upper() or "USD"
        country_code = fstr(form, "prop_country_code", "US").upper() or "US"
        state_code = fstr(form, "prop_state_code").upper() or None
        acq_fx = (
            parse_dec(fstr(form, "prop_acq_fx", "1"), "Acquisition FX")
            if prop_type is PropertyType.FOREIGN_RENTAL
            else ONE
        )
        cap_raw = fstr(form, "prop_tax_cap_pct")
        tax_cap = parse_pct(cap_raw, "Property Tax Cap %") if cap_raw else None
        sale_yr_raw = fstr(form, "prop_planned_sale_year")
        sale_yr = parse_int(sale_yr_raw, "Planned Sale Year") if sale_yr_raw else None

        ptax = GenericPropertyTaxConfig(
            current_assessed_value_usd=parse_dec(
                fstr(form, "prop_assessed_usd", "0"), "Assessed Value (USD)", default=ZERO
            ),
            base_tax_rate=parse_pct(
                fstr(form, "prop_tax_rate_pct", "1.0"), "Base Tax Rate %", default=Decimal("0.01")
            ),
            annual_assessment_cap=tax_cap,
            fixed_parcel_assessments_usd=parse_dec(
                fstr(form, "prop_parcel_usd", "0"), "Fixed Parcel Assessments", default=ZERO
            ),
        )
        ins_maint = InsuranceMaintenanceConfig(
            annual_insurance_usd=parse_dec(
                fstr(form, "prop_insurance_usd", "0"), "Annual Insurance", default=ZERO
            ),
            annual_maintenance_usd=parse_dec(
                fstr(form, "prop_maintenance_usd", "0"), "Annual Maintenance", default=ZERO
            ),
        )

        rental_cfg: RentalOperationsConfig | None = None
        fx_cfg: FxAssumptionsConfig | None = None
        if prop_type in (PropertyType.US_RENTAL, PropertyType.FOREIGN_RENTAL):
            default_fed_dep = (
                Decimal("27.5") if prop_type is PropertyType.US_RENTAL else Decimal("30")
            )
            default_st_dep = (
                Decimal("27.5") if prop_type is PropertyType.US_RENTAL else Decimal("40")
            )
            rental_cfg = RentalOperationsConfig(
                placed_in_service_date=p_date,
                land_value_pct=parse_pct(
                    fstr(form, "prop_land_pct", "20"), "Land Value %", default=Decimal("0.20")
                ),
                depreciation_years_federal=parse_dec(
                    fstr(form, "prop_dep_fed", str(default_fed_dep)),
                    "Fed Depreciation Years",
                    default=default_fed_dep,
                ),
                depreciation_years_state=parse_dec(
                    fstr(form, "prop_dep_state", str(default_st_dep)),
                    "State Depreciation Years",
                    default=default_st_dep,
                ),
                monthly_gross_rent_native=parse_dec(
                    fstr(form, "prop_monthly_rent", "0"), "Monthly Gross Rent", default=ZERO
                ),
                vacancy_rate=parse_pct(
                    fstr(form, "prop_vacancy_pct", "5"), "Vacancy %", default=Decimal("0.05")
                ),
                annual_opex_native=parse_dec(
                    fstr(form, "prop_annual_opex", "0"), "Annual OpEx", default=ZERO
                ),
                foreign_income_tax_effective_rate=parse_pct(
                    fstr(form, "prop_foreign_tax_pct", "0"), "Foreign Tax Rate %", default=ZERO
                ),
            )
        if prop_type is PropertyType.FOREIGN_RENTAL:
            fx_cfg = FxAssumptionsConfig(
                spot_usd_per_native=parse_dec(
                    fstr(form, "prop_fx_spot", str(acq_fx)), "Spot FX (USD per Native)"
                ),
                annual_drift=parse_pct(
                    fstr(form, "prop_fx_drift_pct", "0"), "FX Drift %", default=ZERO
                ),
                annual_volatility=parse_pct(
                    fstr(form, "prop_fx_vol_pct", "8"), "FX Volatility %", default=Decimal("0.08")
                ),
            )

        prop = RealEstatePropertyConfig(
            id=prop_id,
            name=name,
            property_type=prop_type,
            country_code=country_code,
            state_code=state_code,
            native_currency=currency,
            purchase_date=p_date,
            purchase_price_native=parse_dec(fstr(form, "prop_purchase_price"), "Purchase Price"),
            current_market_value_native=parse_dec(
                fstr(form, "prop_market_value"), "Current Market Value"
            ),
            acquisition_fx_usd_per_native=acq_fx,
            planned_sale_date=date(sale_yr, 6, 1) if sale_yr else None,
            property_tax=ptax,
            insurance_and_maintenance=ins_maint,
            rental=rental_cfg,
            fx_assumptions=fx_cfg,
            loans=list(prev.loans) if prev else [],
        )
        updated = [p for p in existing.properties if p.id != prop.id]
        updated.append(prop)
        store.save_profile(existing.model_copy(update={"properties": updated}))
        set_flash(request, ok=f"Saved property '{prop.name}' ({prop.property_type.value}).")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Property error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/real-estate#properties", status_code=303)


@router.post("/real-estate/properties/{prop_id}/delete")
async def delete_generic_property(
    request: Request, prop_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    existing = store.get_profile()
    if existing is not None:
        kept = [p for p in existing.properties if p.id != prop_id]
        store.save_profile(existing.model_copy(update={"properties": kept}))
        set_flash(request, ok="Deleted property and its attached loans.")
    return RedirectResponse("/setup/real-estate#properties", status_code=303)


@router.post("/real-estate/properties/{prop_id}/loans/save")
async def save_property_loan(
    request: Request, prop_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    existing = store.get_profile()
    if existing is None:
        return RedirectResponse("/setup/real-estate#properties", status_code=303)
    target = next((p for p in existing.properties if p.id == prop_id), None)
    if target is None:
        set_flash(request, err="Property not found.")
        return RedirectResponse("/setup/real-estate#properties", status_code=303)

    try:
        loan_name = fstr(form, "loan_name") or "Primary Loan"
        loan_id = fstr(form, "loan_id") or slugify(loan_name, prefix="loan")
        loan_type = LoanType(fstr(form, "loan_type", "mortgage_fixed"))
        is_arm = loan_type is LoanType.MORTGAGE_ARM
        loan = PropertyLoanConfig(
            id=loan_id,
            name=loan_name,
            loan_type=loan_type,
            origination_date=(
                parse_date(fstr(form, "loan_orig_date"), "Loan Origination Date", allow_blank=True)
                or target.purchase_date
            ),
            original_principal=parse_dec(
                fstr(form, "loan_orig_principal", "0"), "Original Principal", default=ZERO
            ),
            current_balance=parse_dec(
                fstr(form, "loan_balance", "0"), "Current Balance", default=ZERO
            ),
            interest_rate_annual=parse_pct(fstr(form, "loan_rate_pct", "5.0"), "Interest Rate %"),
            monthly_payment=parse_dec(
                fstr(form, "loan_monthly_payment", "0"), "Monthly Payment", default=ZERO
            ),
            payoff_date=parse_date(fstr(form, "loan_payoff_date"), "Payoff Date", allow_blank=True),
            is_arm=is_arm,
            arm_reset_date=parse_date(
                fstr(form, "loan_arm_reset_date"), "ARM Reset Date", allow_blank=True
            )
            if is_arm
            else None,
            arm_post_reset_rate_annual=parse_pct(
                fstr(form, "loan_arm_post_rate_pct"), "ARM Post-Reset Rate %"
            )
            if (is_arm and fstr(form, "loan_arm_post_rate_pct"))
            else None,
            credit_limit=parse_dec(
                fstr(form, "loan_credit_limit", "0"), "HELOC Credit Limit", default=ZERO
            ),
        )
        new_loans = [ln for ln in target.loans if ln.id != loan.id]
        new_loans.append(loan)
        new_prop = target.model_copy(update={"loans": new_loans})
        updated_props = [new_prop if p.id == prop_id else p for p in existing.properties]
        store.save_profile(existing.model_copy(update={"properties": updated_props}))
        set_flash(request, ok=f"Saved loan '{loan.name}' on '{target.name}'.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Loan error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/real-estate#properties", status_code=303)


@router.post("/real-estate/properties/{prop_id}/loans/{loan_id}/delete")
async def delete_property_loan(
    request: Request, prop_id: str, loan_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    existing = store.get_profile()
    if existing is not None:
        updated_props = []
        for p in existing.properties:
            if p.id == prop_id:
                updated_props.append(
                    p.model_copy(update={"loans": [ln for ln in p.loans if ln.id != loan_id]})
                )
            else:
                updated_props.append(p)
        store.save_profile(existing.model_copy(update={"properties": updated_props}))
        set_flash(request, ok="Removed loan from property.")
    return RedirectResponse("/setup/real-estate#properties", status_code=303)
