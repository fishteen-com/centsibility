"""Tests for generic multi-property, multi-loan real estate engine."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from centsibility.config import (
    FilingStatus,
    FxAssumptionsConfig,
    GenericPropertyTaxConfig,
    InsuranceMaintenanceConfig,
    LoanType,
    PropertyLoanConfig,
    PropertyType,
    RealEstatePropertyConfig,
    RentalOperationsConfig,
)
from centsibility.domain.real_estate_generic import (
    init_property_runtime_states,
    project_generic_properties_year,
)
from centsibility.money import ZERO


def test_multiple_homes_and_multiple_loans_same_type() -> None:
    """Two residences, one with two fixed mortgages + a HELOC, aggregate accurately."""
    home1 = RealEstatePropertyConfig(
        id="home_main",
        name="Main Residence",
        property_type=PropertyType.PRIMARY_RESIDENCE,
        state_code="TX",
        purchase_date=date(2020, 1, 1),
        purchase_price_native=Decimal("600000.00"),
        current_market_value_native=Decimal("750000.00"),
        loans=[
            PropertyLoanConfig(
                id="mort_1",
                name="First Mortgage",
                loan_type=LoanType.MORTGAGE_FIXED,
                origination_date=date(2020, 1, 1),
                original_principal=Decimal("400000.00"),
                current_balance=Decimal("350000.00"),
                interest_rate_annual=Decimal("0.04"),
                monthly_payment=Decimal("1909.66"),
                payoff_date=date(2050, 1, 1),
            ),
            PropertyLoanConfig(
                id="mort_2",
                name="Second Fixed Mortgage",
                loan_type=LoanType.MORTGAGE_FIXED,
                origination_date=date(2022, 1, 1),
                original_principal=Decimal("100000.00"),
                current_balance=Decimal("85000.00"),
                interest_rate_annual=Decimal("0.06"),
                monthly_payment=Decimal("843.86"),
                payoff_date=date(2037, 1, 1),
            ),
            PropertyLoanConfig(
                id="heloc_1",
                name="Kitchen Remodel HELOC",
                loan_type=LoanType.HELOC,
                origination_date=date(2024, 1, 1),
                original_principal=Decimal("50000.00"),
                current_balance=Decimal("40000.00"),
                credit_limit=Decimal("100000.00"),
                interest_rate_annual=Decimal("0.075"),
                monthly_payment=Decimal("600.00"),
                payoff_date=date(2034, 1, 1),
                used_for_home_improvement=True,
            ),
        ],
        property_tax=GenericPropertyTaxConfig(
            current_assessed_value_usd=Decimal("700000.00"),
            base_tax_rate=Decimal("0.02"),
            annual_assessment_cap=Decimal("0.10"),
        ),
        insurance_and_maintenance=InsuranceMaintenanceConfig(
            annual_insurance_usd=Decimal("3000.00"),
            annual_maintenance_usd=Decimal("5000.00"),
        ),
    )

    home2 = RealEstatePropertyConfig(
        id="cabin",
        name="Mountain Vacation Home",
        property_type=PropertyType.SECOND_HOME,
        state_code="CO",
        purchase_date=date(2023, 6, 1),
        purchase_price_native=Decimal("400000.00"),
        current_market_value_native=Decimal("420000.00"),
        loans=[
            PropertyLoanConfig(
                id="cabin_mort",
                name="Cabin Mortgage",
                loan_type=LoanType.MORTGAGE_FIXED,
                origination_date=date(2023, 6, 1),
                original_principal=Decimal("300000.00"),
                current_balance=Decimal("285000.00"),
                interest_rate_annual=Decimal("0.065"),
                monthly_payment=Decimal("1896.20"),
                payoff_date=date(2053, 6, 1),
            )
        ],
        property_tax=GenericPropertyTaxConfig(
            current_assessed_value_usd=Decimal("400000.00"),
            base_tax_rate=Decimal("0.006"),
        ),
    )

    states = init_property_runtime_states([home1, home2])
    agg = project_generic_properties_year(
        year=2027,
        year_index=0,
        properties=[home1, home2],
        states=states,
        cpi_annual=Decimal("0.025"),
        filing_status=FilingStatus.MFJ,
    )

    assert agg.personal_housing_outflow_usd > Decimal("80000.00")
    assert agg.personal_property_tax_usd == Decimal("16400.00")  # $14,000 + $2,400
    assert agg.deductible_mortgage_interest_fed_usd > Decimal("35000.00")
    assert agg.total_ending_debt_usd < Decimal("760000.00")
    assert agg.total_ending_equity_usd > Decimal("400000.00")


def test_us_domestic_rental_macrs_depreciation_and_schedule_e() -> None:
    rental = RealEstatePropertyConfig(
        id="us_rental_1",
        name="Austin Duplex",
        property_type=PropertyType.US_RENTAL,
        state_code="TX",
        purchase_date=date(2022, 1, 1),
        purchase_price_native=Decimal("500000.00"),
        current_market_value_native=Decimal("550000.00"),
        loans=[
            PropertyLoanConfig(
                id="rental_mort",
                name="Rental Mortgage",
                loan_type=LoanType.MORTGAGE_FIXED,
                origination_date=date(2022, 1, 1),
                original_principal=Decimal("350000.00"),
                current_balance=Decimal("320000.00"),
                interest_rate_annual=Decimal("0.05"),
                monthly_payment=Decimal("1878.88"),
                payoff_date=date(2052, 1, 1),
            )
        ],
        rental=RentalOperationsConfig(
            placed_in_service_date=date(2022, 1, 1),
            depreciation_years_federal=Decimal("27.5"),
            depreciation_years_state=Decimal("27.5"),
            land_value_pct=Decimal("0.20"),
            monthly_gross_rent_native=Decimal("3500.00"),
            vacancy_rate=Decimal("0.05"),
            annual_opex_native=Decimal("6000.00"),
        ),
    )

    states = init_property_runtime_states([rental])
    agg = project_generic_properties_year(
        year=2027,
        year_index=0,
        properties=[rental],
        states=states,
        cpi_annual=Decimal("0.025"),
        filing_status=FilingStatus.MFJ,
    )

    # Gross rent = $42,000 * 0.95 = $39,900; OpEx = $6,000; Debt service ~$22,547 -> positive CF
    assert agg.rental_net_cash_flow_usd > Decimal("10000.00")
    # Depreciation = $400,000 / 27.5 = $14,545.45; interest ~$15,850 -> modest positive Schedule E
    assert agg.schedule_e_net_fed_usd > ZERO
    assert agg.foreign_income_tax_paid_usd == ZERO
    assert agg.sec988_ordinary_fx_usd == ZERO


def test_planned_primary_home_sale_with_sec121_exclusion() -> None:
    home = RealEstatePropertyConfig(
        id="sell_home",
        name="Downsize Home",
        property_type=PropertyType.PRIMARY_RESIDENCE,
        purchase_date=date(2015, 1, 1),
        purchase_price_native=Decimal("500000.00"),
        current_market_value_native=Decimal("1200000.00"),
        planned_sale_date=date(2027, 6, 1),
        selling_cost_pct=Decimal("0.05"),
    )
    states = init_property_runtime_states([home])
    agg = project_generic_properties_year(
        year=2027,
        year_index=0,
        properties=[home],
        states=states,
        cpi_annual=Decimal("0.025"),
        filing_status=FilingStatus.MFJ,
    )
    # Gross $1.2M - 5% ($60k) = $1,140,000; basis $500k -> gain $640k - $500k MFJ = $140k LTCG
    assert agg.sale_net_proceeds_usd == Decimal("1140000.00")
    assert agg.sale_taxable_ltcg_usd == Decimal("140000.00")
    assert agg.total_ending_equity_usd == ZERO


def test_foreign_rental_sec988_and_ftc() -> None:
    prop = RealEstatePropertyConfig(
        id="eu_flat",
        name="Lisbon Flat",
        property_type=PropertyType.FOREIGN_RENTAL,
        country_code="PT",
        native_currency="EUR",
        purchase_date=date(2021, 1, 1),
        purchase_price_native=Decimal("300000.00"),
        current_market_value_native=Decimal("340000.00"),
        acquisition_fx_usd_per_native=Decimal("1.20"),
        fx_assumptions=FxAssumptionsConfig(spot_usd_per_native=Decimal("1.10")),
        loans=[
            PropertyLoanConfig(
                id="eur_mort",
                name="EUR Mortgage",
                loan_type=LoanType.MORTGAGE_FIXED,
                currency="EUR",
                origination_date=date(2021, 1, 1),
                origination_fx_usd_per_native=Decimal("1.20"),
                original_principal=Decimal("200000.00"),
                current_balance=Decimal("180000.00"),
                interest_rate_annual=Decimal("0.03"),
                monthly_payment=Decimal("950.00"),
                payoff_date=date(2046, 1, 1),
            )
        ],
        rental=RentalOperationsConfig(
            placed_in_service_date=date(2021, 1, 1),
            depreciation_years_federal=Decimal("30"),
            depreciation_years_state=Decimal("40"),
            monthly_gross_rent_native=Decimal("2000.00"),
            annual_opex_native=Decimal("3000.00"),
            foreign_income_tax_effective_rate=Decimal("0.25"),
        ),
    )
    states = init_property_runtime_states([prop])
    agg = project_generic_properties_year(
        year=2027,
        year_index=0,
        properties=[prop],
        states=states,
        cpi_annual=Decimal("0.025"),
        filing_status=FilingStatus.MFJ,
    )
    assert agg.foreign_income_tax_paid_usd > ZERO
    # EUR weakened from 1.20 -> 1.10, so repaying EUR principal creates positive Sec 988 gain
    assert agg.sec988_ordinary_fx_usd > ZERO
