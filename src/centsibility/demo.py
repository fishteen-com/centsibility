"""Synthetic demo household fixture builder for first-time evaluation and previews."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from centsibility.config import (
    AcaCoveredCaConfig,
    AcaOopConfig,
    FilingStatus,
    GenericPropertyTaxConfig,
    GuardrailsConfig,
    HouseholdConfig,
    HouseholdMemberConfig,
    IncomeStreamConfig,
    IncomeStreamType,
    InsuranceMaintenanceConfig,
    LoanType,
    MonteCarloConfig,
    PropertyLoanConfig,
    PropertyType,
    RealEstatePropertyConfig,
    RetirementStrategyConfig,
    SimulationAssumptionsConfig,
    SocialSecurityConfig,
    TaxBucket,
    WithdrawalOrderConfig,
)
from centsibility.money import ZERO
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    ProfileState,
    SpendingMode,
    SpendingState,
    UiAccount,
    UiPosition,
    UiTaxLot,
)


def build_synthetic_demo_data() -> tuple[ProfileState, list[UiAccount], SpendingState]:
    """Create a complete, 100% synthetic FIRE demo household for first-time evaluation."""
    profile = ProfileState(
        household=HouseholdConfig(
            filing_status=FilingStatus.MFJ,
            state="CO",
            household_size=2,
            members=[
                HouseholdMemberConfig(
                    id="primary",
                    birth_date=date(1978, 5, 15),
                    retirement_date=date(2027, 1, 1),
                    life_expectancy_age=92,
                    social_security=SocialSecurityConfig(
                        claiming_age=70, pia_monthly_usd=Decimal("3200.00")
                    ),
                ),
                HouseholdMemberConfig(
                    id="spouse",
                    birth_date=date(1980, 9, 20),
                    retirement_date=date(2027, 1, 1),
                    life_expectancy_age=92,
                    social_security=SocialSecurityConfig(
                        claiming_age=67, pia_monthly_usd=Decimal("2400.00")
                    ),
                ),
            ],
        ),
        properties=[
            RealEstatePropertyConfig(
                id="demo_home",
                name="Primary Home (Denver)",
                property_type=PropertyType.PRIMARY_RESIDENCE,
                state_code="CO",
                purchase_date=date(2016, 7, 1),
                purchase_price_native=Decimal("520000.00"),
                current_market_value_native=Decimal("780000.00"),
                loans=[
                    PropertyLoanConfig(
                        id="demo_mort_1",
                        name="Primary 30-yr Fixed",
                        loan_type=LoanType.MORTGAGE_FIXED,
                        origination_date=date(2016, 7, 1),
                        original_principal=Decimal("416000.00"),
                        current_balance=Decimal("265000.00"),
                        interest_rate_annual=Decimal("0.0325"),
                        monthly_payment=Decimal("1810.45"),
                        payoff_date=date(2046, 7, 1),
                    )
                ],
                property_tax=GenericPropertyTaxConfig(
                    current_assessed_value_usd=Decimal("750000.00"),
                    base_tax_rate=Decimal("0.0055"),
                ),
                insurance_and_maintenance=InsuranceMaintenanceConfig(
                    annual_insurance_usd=Decimal("2600.00"),
                    annual_maintenance_usd=Decimal("4800.00"),
                ),
            )
        ],
        income_streams=[
            IncomeStreamConfig(
                id="demo_consulting",
                name="Part-Time Consulting (Coast Bridge)",
                owner_id="primary",
                stream_type=IncomeStreamType.SELF_EMPLOYMENT,
                annual_amount_usd=Decimal("18000.00"),
                start_year=2027,
                end_year=2029,
                end_at_retirement=False,
            ),
        ],
        aca_covered_ca=AcaCoveredCaConfig(
            enabled=True,
            benchmark_silver_monthly_age40_usd=Decimal("520.00"),
            estimated_oop_by_csr_tier_usd=AcaOopConfig(
                csr_94=Decimal("1200.00"),
                csr_87=Decimal("2800.00"),
                csr_73=Decimal("5400.00"),
                silver_standard=Decimal("8200.00"),
            ),
        ),
        retirement_strategy=RetirementStrategyConfig(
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
            guardrails=GuardrailsConfig(
                initial_withdrawal_rate=Decimal("0.04"),
                upper_guardrail_factor=Decimal("1.20"),
                lower_guardrail_factor=Decimal("0.80"),
                adjustment_pct=Decimal("0.10"),
            ),
        ),
        simulation_assumptions=SimulationAssumptionsConfig(
            start_year=2027,
            cpi_annual=Decimal("0.025"),
            expected_returns_nominal={
                "us_equity": Decimal("0.080"),
                "intl_equity": Decimal("0.072"),
                "bonds": Decimal("0.044"),
                "cash_treasury": Decimal("0.036"),
            },
            monte_carlo=MonteCarloConfig(
                paths=2000,
                seed=42,
                volatilities={
                    "us_equity": Decimal("0.16"),
                    "intl_equity": Decimal("0.18"),
                    "bonds": Decimal("0.06"),
                    "cpi": Decimal("0.015"),
                },
            ),
        ),
    )

    accounts = [
        UiAccount(
            id="demo_cash",
            name="US Treasury Buffer",
            owner_id="primary",
            tax_bucket=TaxBucket.CASH_TREASURY,
            balance_usd=Decimal("85000.00"),
            ca_treasury_exempt_pct=Decimal("0.98"),
            asset_class_weights={"cash_treasury": Decimal("1.00")},
        ),
        UiAccount(
            id="demo_taxable",
            name="Joint Taxable Brokerage",
            owner_id="primary",
            tax_bucket=TaxBucket.TAXABLE_BROKERAGE,
            balance_usd=Decimal("980000.00"),
            dividend_yield=Decimal("0.016"),
            qualified_dividend_ratio=Decimal("0.88"),
            asset_class_weights={"us_equity": Decimal("0.72"), "intl_equity": Decimal("0.28")},
        ),
        UiAccount(
            id="demo_401k",
            name="Traditional 401(k)",
            owner_id="primary",
            tax_bucket=TaxBucket.TRADITIONAL_401K,
            balance_usd=Decimal("1250000.00"),
            rule_of_55_eligible=True,
            asset_class_weights={"us_equity": Decimal("0.70"), "bonds": Decimal("0.30")},
        ),
        UiAccount(
            id="demo_roth",
            name="Roth IRA",
            owner_id="primary",
            tax_bucket=TaxBucket.ROTH_IRA,
            balance_usd=Decimal("320000.00"),
            original_contributions_usd=Decimal("110000.00"),
            asset_class_weights={"us_equity": Decimal("0.85"), "intl_equity": Decimal("0.15")},
        ),
        UiAccount(
            id="demo_hsa",
            name="Family HSA",
            owner_id="primary",
            tax_bucket=TaxBucket.HSA,
            balance_usd=Decimal("90000.00"),
            asset_class_weights={"us_equity": Decimal("0.80"), "bonds": Decimal("0.20")},
        ),
    ]

    spending = SpendingState(
        mode=SpendingMode.ESTIMATOR,
        monthly_essential_usd=Decimal("3800.00"),
        monthly_healthcare_usd=Decimal("500.00"),
        monthly_discretionary_usd=Decimal("1700.00"),
        monthly_ends_at_retirement_usd=ZERO,
    )
    return profile, accounts, spending


def build_synthetic_demo_holdings() -> tuple[list[UiTaxLot], list[UiPosition]]:
    """Itemized taxable lots and retirement positions matching the synthetic demo accounts."""
    lots = [
        UiTaxLot(
            id="demo_lot_vxus_loss",
            account_id="demo_taxable",
            symbol="VXUS",
            lot_number="LOT-2024-A",
            acquired_date=date(2024, 3, 15),
            quantity=Decimal("800"),
            cost_basis_usd=Decimal("51200.00"),
            current_price_usd=Decimal("62.50"),
            current_value_usd=Decimal("50000.00"),
        ),
        UiTaxLot(
            id="demo_lot_vti_high_basis",
            account_id="demo_taxable",
            symbol="VTI",
            lot_number="LOT-2025-B",
            acquired_date=date(2025, 2, 10),
            quantity=Decimal("400"),
            cost_basis_usd=Decimal("108000.00"),
            current_price_usd=Decimal("285.00"),
            current_value_usd=Decimal("114000.00"),
        ),
        UiTaxLot(
            id="demo_lot_vxus_mid",
            account_id="demo_taxable",
            symbol="VXUS",
            lot_number="LOT-2021-C",
            acquired_date=date(2021, 6, 18),
            quantity=Decimal("2400"),
            cost_basis_usd=Decimal("132000.00"),
            current_price_usd=Decimal("62.50"),
            current_value_usd=Decimal("150000.00"),
        ),
        UiTaxLot(
            id="demo_lot_vti_mid",
            account_id="demo_taxable",
            symbol="VTI",
            lot_number="LOT-2020-D",
            acquired_date=date(2020, 4, 22),
            quantity=Decimal("1200"),
            cost_basis_usd=Decimal("186000.00"),
            current_price_usd=Decimal("285.00"),
            current_value_usd=Decimal("342000.00"),
        ),
        UiTaxLot(
            id="demo_lot_vti_low_basis",
            account_id="demo_taxable",
            symbol="VTI",
            lot_number="LOT-2017-E",
            acquired_date=date(2017, 9, 12),
            quantity=Decimal("870"),
            cost_basis_usd=Decimal("113100.00"),
            current_price_usd=Decimal("285.00"),
            current_value_usd=Decimal("247950.00"),
        ),
        UiTaxLot(
            id="demo_lot_vxus_recent",
            account_id="demo_taxable",
            symbol="VXUS",
            lot_number="LOT-2026-F",
            acquired_date=date(2026, 8, 1),
            quantity=Decimal("1216.8"),
            cost_basis_usd=Decimal("73008.00"),
            current_price_usd=Decimal("62.50"),
            current_value_usd=Decimal("76050.00"),
        ),
    ]
    positions = [
        UiPosition(
            id="demo_pos_401k_vti",
            account_id="demo_401k",
            symbol="VTI",
            quantity=Decimal("3070.1754"),
            current_price_usd=Decimal("285.00"),
            current_value_usd=Decimal("875000.00"),
        ),
        UiPosition(
            id="demo_pos_401k_bnd",
            account_id="demo_401k",
            symbol="BND",
            quantity=Decimal("5000"),
            current_price_usd=Decimal("75.00"),
            current_value_usd=Decimal("375000.00"),
        ),
        UiPosition(
            id="demo_pos_roth_vti",
            account_id="demo_roth",
            symbol="VTI",
            quantity=Decimal("954.3860"),
            current_price_usd=Decimal("285.00"),
            current_value_usd=Decimal("272000.00"),
        ),
        UiPosition(
            id="demo_pos_roth_vxus",
            account_id="demo_roth",
            symbol="VXUS",
            quantity=Decimal("768"),
            current_price_usd=Decimal("62.50"),
            current_value_usd=Decimal("48000.00"),
        ),
        UiPosition(
            id="demo_pos_hsa_vti",
            account_id="demo_hsa",
            symbol="VTI",
            quantity=Decimal("252.6316"),
            current_price_usd=Decimal("285.00"),
            current_value_usd=Decimal("72000.00"),
        ),
        UiPosition(
            id="demo_pos_hsa_bnd",
            account_id="demo_hsa",
            symbol="BND",
            quantity=Decimal("240"),
            current_price_usd=Decimal("75.00"),
            current_value_usd=Decimal("18000.00"),
        ),
    ]
    return lots, positions


def seed_synthetic_demo_store(store: CentsibilityStore) -> dict[str, int]:
    """Populate a CentsibilityStore with the synthetic FIRE demo household and holdings."""
    profile, accounts, spending = build_synthetic_demo_data()
    lots, positions = build_synthetic_demo_holdings()
    store.save_profile(profile)
    for existing in store.list_accounts():
        store.delete_account(existing.id)
    for acct in accounts:
        store.upsert_account(acct)
    for lot in lots:
        store.upsert_lot(lot)
    for pos in positions:
        store.upsert_position(pos)
    store.save_spending(spending)
    store.set_demo_mode(True)
    return {
        "accounts": len(accounts),
        "lots": len(lots),
        "positions": len(positions),
        "properties": len(profile.properties),
        "income_streams": len(profile.income_streams),
    }
