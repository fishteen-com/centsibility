"""Strict Pydantic v2 configuration schema for `config.yaml`.

All monetary values and rates deserialize strictly to `Decimal` (IEEE-754 floats rejected).
"""

from __future__ import annotations

import enum
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from centsibility.money import ONE, ZERO, ensure_decimal

TCJA_ADS_EFFECTIVE_DATE = date(2018, 1, 1)


MAX_STRICT_DECIMAL = Decimal("1000000000000000")  # $1 quadrillion cap (safe for quantize_cents)


def _strict_decimal_validator(value: Any) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"Booleans are forbidden for financial fields ({value!r})")
    if isinstance(value, float):
        raise ValueError(
            f"Floats are forbidden for financial fields ({value!r}); "
            "quote numeric decimals in YAML (e.g., '0.025') or pass Decimal"
        )
    try:
        dec = ensure_decimal(value, field_name="config decimal")
    except TypeError as exc:
        raise ValueError(str(exc)) from exc
    if abs(dec) > MAX_STRICT_DECIMAL:
        raise ValueError(f"Decimal value exceeds supported magnitude ({value!r})")
    return dec


StrictDecimal = Annotated[Decimal, BeforeValidator(_strict_decimal_validator)]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class FilingStatus(enum.StrEnum):
    MFJ = "mfj"
    SINGLE = "single"
    MFS = "mfs"
    HOH = "hoh"


class SpendingBehavior(enum.StrEnum):
    ESSENTIAL_ONGOING = "essential_ongoing"
    DISCRETIONARY_ONGOING = "discretionary_ongoing"
    ENDS_AT_RETIREMENT = "ends_at_retirement"
    ENDS_ON_DATE = "ends_on_date"
    MANAGED_BY_REAL_ESTATE = "managed_by_real_estate"


class InflationCurve(enum.StrEnum):
    CPI = "cpi"
    CPI_PLUS = "cpi_plus"
    HEALTHCARE_CPI = "healthcare_cpi"
    FIXED = "fixed"


class TaxBucket(enum.StrEnum):
    CASH_TREASURY = "cash_treasury"
    TAXABLE_BROKERAGE = "taxable_brokerage"
    TRADITIONAL_IRA = "traditional_ira"
    TRADITIONAL_401K = "traditional_401k"
    TRADITIONAL_403B = "traditional_403b"
    ROTH_IRA = "roth_ira"
    ROTH_401K = "roth_401k"
    HSA = "hsa"


class BrokerageFormat(enum.StrEnum):
    FIDELITY = "fidelity"
    VANGUARD = "vanguard"
    SCHWAB = "schwab"
    CANONICAL = "canonical"


class LotSelectionStrategy(enum.StrEnum):
    HIGH_BASIS_FIRST = "high_basis_first"
    TAX_LOSS_THEN_HIGH_BASIS = "tax_loss_then_high_basis"
    GAIN_NEUTRAL = "gain_neutral"
    ZERO_LOSS_HIGH_BASIS = "zero_loss_high_basis"
    TAX_GAIN_HARVEST = "tax_gain_harvest"
    FIFO = "fifo"


class SeppMethod(enum.StrEnum):
    RMD = "rmd"
    FIXED_AMORTIZATION = "fixed_amortization"
    FIXED_ANNUITIZATION = "fixed_annuitization"


class PropertyType(enum.StrEnum):
    PRIMARY_RESIDENCE = "primary_residence"
    SECOND_HOME = "second_home"
    US_RENTAL = "us_rental"
    FOREIGN_RENTAL = "foreign_rental"
    LAND = "land"


class LoanType(enum.StrEnum):
    MORTGAGE_FIXED = "mortgage_fixed"
    MORTGAGE_ARM = "mortgage_arm"
    HELOC = "heloc"
    SECOND_MORTGAGE = "second_mortgage"
    OTHER = "other"


class IncomeStreamType(enum.StrEnum):
    W2_SALARY = "w2_salary"
    SELF_EMPLOYMENT = "self_employment"
    PENSION = "pension"
    ANNUITY = "annuity"
    ONE_TIME = "one_time"
    OTHER_PASSIVE = "other_passive"


class IncomeTaxTreatment(enum.StrEnum):
    ORDINARY = "ordinary"
    LTCG = "ltcg"
    TAX_FREE = "tax_free"


class IncomeStreamConfig(StrictModel):
    """Generic earned, pension, annuity, or one-time income stream."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    enabled: bool = True
    owner_id: str | None = None
    stream_type: IncomeStreamType = IncomeStreamType.W2_SALARY
    tax_treatment: IncomeTaxTreatment = IncomeTaxTreatment.ORDINARY
    annual_amount_usd: StrictDecimal = Field(ge=ZERO)
    annual_growth_rate: StrictDecimal = Field(
        default=Decimal("0.025"), ge=Decimal("-0.20"), le=Decimal("0.30")
    )
    inflate_with_cpi: bool = False
    start_year: int | None = Field(default=None, ge=1950, le=2150)
    end_year: int | None = Field(default=None, ge=1950, le=2150)
    end_at_retirement: bool = True
    # Optional annual retirement-account contributions funded from this income stream
    pretax_401k_contribution_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    roth_contribution_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    hsa_contribution_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    employer_match_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)

    @model_validator(mode="after")
    def _validate_years(self) -> IncomeStreamConfig:
        if (
            self.start_year is not None
            and self.end_year is not None
            and self.end_year < self.start_year
        ):
            raise ValueError(
                f"Income stream {self.id!r} end_year ({self.end_year}) "
                f"cannot be before start_year ({self.start_year})"
            )
        return self


class SocialSecurityConfig(StrictModel):
    claiming_age: int = Field(ge=62, le=70)
    pia_monthly_usd: StrictDecimal = Field(ge=ZERO)
    eligible: bool = True


class HouseholdMemberConfig(StrictModel):
    id: str = Field(min_length=1)
    birth_date: date
    retirement_date: date
    life_expectancy_age: int = Field(ge=60, le=115, default=95)
    social_security: SocialSecurityConfig
    form_8606_nondeductible_basis_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)


class HouseholdConfig(StrictModel):
    filing_status: FilingStatus = FilingStatus.MFJ
    state: str = Field(default="CA", pattern=r"^[A-Z]{2}$")
    ca_rating_area: int = Field(ge=1, le=19, default=7)
    household_size: int = Field(ge=1, le=12)
    members: list[HouseholdMemberConfig] = Field(min_length=1)
    # Prior 2 calendar years' Federal MAGI (+ tax-exempt muni interest) for Year 1 & Year 2 IRMAA
    prior_year_magi_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    two_years_ago_magi_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    # Optional overrides for multi-state / local city income tax (e.g., NYC)
    custom_state_effective_rate: StrictDecimal | None = Field(
        default=None, ge=ZERO, le=Decimal("0.25")
    )
    local_tax_rate: StrictDecimal = Field(default=ZERO, ge=ZERO, le=Decimal("0.15"))

    @model_validator(mode="after")
    def _validate_members(self) -> HouseholdConfig:
        ids = [m.id for m in self.members]
        if len(ids) != len(set(ids)):
            raise ValueError("household.members ids must be unique")
        if self.filing_status is FilingStatus.MFJ and len(self.members) < 2:
            raise ValueError("MFJ filing_status requires at least 2 household members")
        if self.household_size < len(self.members):
            raise ValueError("household_size cannot be less than len(members)")
        return self


class ActualBudgetConfig(StrictModel):
    sync_id: str = Field(min_length=1)
    currency: str = Field(default="USD", pattern=r"^USD$")
    e2ee_secret_name: str | None = "actual_e2ee_us"
    trailing_windows_months: list[int] = Field(default_factory=lambda: [12, 24, 36], min_length=1)
    default_window_months: int = 24
    guardrail_drift_alert_pct: StrictDecimal = Field(default=Decimal("0.05"), ge=ZERO, le=ONE)

    @model_validator(mode="after")
    def _validate_windows(self) -> ActualBudgetConfig:
        if any(w <= 0 for w in self.trailing_windows_months):
            raise ValueError("trailing_windows_months entries must be positive")
        if self.default_window_months not in self.trailing_windows_months:
            raise ValueError("default_window_months must be included in trailing_windows_months")
        return self


class SpendingCategoryRule(StrictModel):
    match_group: str | None = None
    match_category: str | None = None
    behavior: SpendingBehavior
    inflation_curve: InflationCurve = InflationCurve.CPI
    end_date: date | None = None

    @model_validator(mode="after")
    def _validate_rule(self) -> SpendingCategoryRule:
        if not self.match_group and not self.match_category:
            raise ValueError("Each spending rule must set match_group and/or match_category")
        if self.behavior is SpendingBehavior.ENDS_ON_DATE and self.end_date is None:
            raise ValueError("ends_on_date rule requires end_date")
        return self


class SpendingCategoriesConfig(StrictModel):
    default_behavior: SpendingBehavior = SpendingBehavior.DISCRETIONARY_ONGOING
    rules: list[SpendingCategoryRule] = Field(default_factory=list)


class RothConversionCohortConfig(StrictModel):
    tax_year: int = Field(ge=1998, le=2100)
    taxable_converted_usd: StrictDecimal = Field(ge=ZERO)
    nontaxable_converted_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)


class AccountConfig(StrictModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    actual_account_name: str | None = None
    owner_id: str = Field(min_length=1)
    tax_bucket: TaxBucket
    brokerage_format: BrokerageFormat | None = None
    lot_csv_glob: str | None = None
    lot_selection_strategy: LotSelectionStrategy = LotSelectionStrategy.HIGH_BASIS_FIRST
    ca_treasury_exempt_pct: StrictDecimal = Field(default=ZERO, ge=ZERO, le=ONE)
    dividend_yield: StrictDecimal = Field(default=ZERO, ge=ZERO, le=ONE)
    qualified_dividend_ratio: StrictDecimal = Field(default=ZERO, ge=ZERO, le=ONE)
    rule_of_55_eligible: bool = False
    original_contributions_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    conversion_cohorts: list[RothConversionCohortConfig] = Field(default_factory=list)
    ca_hsa_cost_basis_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    annual_turnover_gain_rate: StrictDecimal = Field(default=ZERO, ge=ZERO, le=ONE)
    unreimbursed_medical_receipts_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    asset_class_weights: dict[str, StrictDecimal] = Field(min_length=1)

    @model_validator(mode="before")
    @classmethod
    def _accept_generic_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "state_treasury_exempt_pct" in d and "ca_treasury_exempt_pct" not in d:
                d["ca_treasury_exempt_pct"] = d.pop("state_treasury_exempt_pct")
            if "nonconforming_hsa_cost_basis_usd" in d and "ca_hsa_cost_basis_usd" not in d:
                d["ca_hsa_cost_basis_usd"] = d.pop("nonconforming_hsa_cost_basis_usd")
            return d
        return data

    @property
    def state_treasury_exempt_pct(self) -> Decimal:
        return self.ca_treasury_exempt_pct

    @property
    def nonconforming_hsa_cost_basis_usd(self) -> Decimal:
        return self.ca_hsa_cost_basis_usd

    @model_validator(mode="after")
    def _validate_weights(self) -> AccountConfig:
        for asset, weight in self.asset_class_weights.items():
            if weight < ZERO or weight > ONE:
                raise ValueError(f"Asset weight for {asset!r} must be between 0 and 1")
        total = sum(self.asset_class_weights.values(), ZERO)
        if abs(total - ONE) > Decimal("0.0001"):
            raise ValueError(
                f"Account {self.id!r} asset_class_weights must sum to 1.0, got {total}"
            )
        return self


class PrimaryMortgageConfig(StrictModel):
    original_principal_usd: StrictDecimal = Field(gt=ZERO)
    current_balance_usd: StrictDecimal = Field(ge=ZERO)
    interest_rate_annual: StrictDecimal = Field(ge=ZERO, lt=ONE)
    monthly_pi_usd: StrictDecimal = Field(ge=ZERO)
    payoff_date: date
    origination_date: date
    fed_deductible_debt_cap_usd: StrictDecimal = Field(default=Decimal("750000.00"), ge=ZERO)
    ca_deductible_debt_cap_usd: StrictDecimal = Field(default=Decimal("1000000.00"), ge=ZERO)
    # Optional Adjustable-Rate Mortgage (ARM) reset parameters
    is_arm: bool = False
    arm_reset_date: date | None = None
    arm_post_reset_rate_annual: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_initial_cap: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_periodic_cap: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_lifetime_cap: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_floor_rate: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_reset_interval_months: int = Field(default=12, ge=1, le=60)


class CaPropertyTaxConfig(StrictModel):
    current_assessed_value_usd: StrictDecimal = Field(ge=ZERO)
    base_tax_rate: StrictDecimal = Field(ge=ZERO, le=Decimal("0.05"))
    prop13_annual_cap: StrictDecimal = Field(default=Decimal("0.02"), ge=ZERO, le=Decimal("0.02"))
    fixed_parcel_assessments_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    assessments_inflation_curve: InflationCurve = InflationCurve.CPI


class InsuranceMaintenanceConfig(StrictModel):
    annual_insurance_usd: StrictDecimal = Field(ge=ZERO)
    annual_maintenance_usd: StrictDecimal = Field(ge=ZERO)
    inflation_spread_over_cpi: StrictDecimal = Field(default=Decimal("0.015"), ge=Decimal("-0.05"))
    inflate_with_cpi: bool = True


class PayoffComparisonConfig(StrictModel):
    enabled: bool = True
    candidate_payoff_dates: list[date] = Field(default_factory=list)
    funding_source_priority: list[TaxBucket] = Field(
        default_factory=lambda: [TaxBucket.CASH_TREASURY, TaxBucket.TAXABLE_BROKERAGE]
    )


class PrimaryHelocConfig(StrictModel):
    """Home Equity Line of Credit (HELOC) secured by the primary residence."""

    enabled: bool = True
    credit_limit_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    current_balance_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    interest_rate_annual: StrictDecimal = Field(default=Decimal("0.075"), ge=ZERO, lt=ONE)
    monthly_payment_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    interest_only_until_date: date | None = None
    payoff_date: date | None = None
    used_for_home_improvement: bool = True


class PrimaryResidenceCaConfig(StrictModel):
    enabled: bool = True
    purchase_date: date
    purchase_price_usd: StrictDecimal = Field(gt=ZERO)
    capital_improvements_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    current_market_value_usd: StrictDecimal = Field(gt=ZERO)
    home_appreciation_annual: StrictDecimal | None = Field(
        default=None, ge=Decimal("-0.10"), le=Decimal("0.20")
    )
    mortgage: PrimaryMortgageConfig
    heloc: PrimaryHelocConfig | None = None
    property_tax: CaPropertyTaxConfig
    insurance_and_maintenance: InsuranceMaintenanceConfig
    payoff_comparison: PayoffComparisonConfig = Field(default_factory=PayoffComparisonConfig)


class CapitalImprovementConfig(StrictModel):
    date: date
    amount_native: StrictDecimal = Field(gt=ZERO)
    fx_usd_per_native: StrictDecimal = Field(gt=ZERO)


class ForeignMortgageConfig(StrictModel):
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    origination_date: date
    origination_fx_usd_per_native: StrictDecimal = Field(gt=ZERO)
    original_principal_native: StrictDecimal = Field(gt=ZERO)
    current_balance_native: StrictDecimal = Field(ge=ZERO)
    interest_rate_annual: StrictDecimal = Field(ge=ZERO, lt=ONE)
    monthly_pi_native: StrictDecimal = Field(ge=ZERO)
    payoff_date: date
    sec988_warning_threshold_usd: StrictDecimal = Field(default=Decimal("500.00"), ge=ZERO)


class ForeignRentalOpsConfig(StrictModel):
    monthly_gross_rent_native: StrictDecimal = Field(ge=ZERO)
    vacancy_rate: StrictDecimal = Field(default=Decimal("0.05"), ge=ZERO, lt=ONE)
    annual_opex_native: StrictDecimal = Field(ge=ZERO)
    rent_inflation_native: StrictDecimal = Field(default=Decimal("0.025"))
    opex_inflation_native: StrictDecimal = Field(default=Decimal("0.030"))
    foreign_income_tax_effective_rate: StrictDecimal = Field(ge=ZERO, lt=ONE)


class ForeignCarryforwardsConfig(StrictModel):
    federal_pal_suspended_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    california_pal_suspended_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    federal_ftc_carryforward_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)


class FxAssumptionsConfig(StrictModel):
    spot_usd_per_native: StrictDecimal = Field(gt=ZERO)
    annual_drift: StrictDecimal = Field(default=ZERO)
    annual_volatility: StrictDecimal = Field(default=Decimal("0.08"), ge=ZERO)


class ForeignRentalPropertyConfig(StrictModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    country_code: str = Field(pattern=r"^[A-Z]{2}$")
    native_currency: str = Field(pattern=r"^[A-Z]{3}$")
    placed_in_service_date: date
    depreciation_years_federal: int = Field(ge=1, le=50)
    depreciation_years_california: int = Field(default=40, ge=1, le=50)
    allow_custom_ads_years: bool = False
    purchase_price_native: StrictDecimal = Field(gt=ZERO)
    land_value_pct: StrictDecimal = Field(ge=ZERO, lt=ONE)
    closing_costs_capitalized_native: StrictDecimal = Field(default=ZERO, ge=ZERO)
    acquisition_fx_usd_per_native: StrictDecimal = Field(gt=ZERO)
    capital_improvements: list[CapitalImprovementConfig] = Field(default_factory=list)
    mortgage: ForeignMortgageConfig
    operations: ForeignRentalOpsConfig
    carryforwards_initial: ForeignCarryforwardsConfig = Field(
        default_factory=ForeignCarryforwardsConfig
    )
    fx_assumptions: FxAssumptionsConfig

    @model_validator(mode="after")
    def _validate_ads_and_currency(self) -> ForeignRentalPropertyConfig:
        if self.mortgage.currency != self.native_currency:
            raise ValueError(
                f"Foreign mortgage currency ({self.mortgage.currency}) must match "
                f"property native_currency ({self.native_currency})"
            )
        if not self.allow_custom_ads_years:
            expected_fed = 30 if self.placed_in_service_date >= TCJA_ADS_EFFECTIVE_DATE else 40
            if self.depreciation_years_federal != expected_fed:
                raise ValueError(
                    f"Federal ADS depreciation for placed_in_service_date "
                    f"{self.placed_in_service_date} must be {expected_fed} years "
                    f"(got {self.depreciation_years_federal}); "
                    "set allow_custom_ads_years=true to override"
                )
            if self.depreciation_years_california != 40:
                raise ValueError(
                    "California FTB foreign rental ADS depreciation is 40 years; "
                    "set allow_custom_ads_years=true to override"
                )
        return self


class PropertyLoanConfig(StrictModel):
    """Generic real estate loan (fixed/ARM mortgage, HELOC, 2nd mortgage, etc.)."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    enabled: bool = True
    loan_type: LoanType = LoanType.MORTGAGE_FIXED
    currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    origination_date: date
    origination_fx_usd_per_native: StrictDecimal = Field(default=ONE, gt=ZERO)
    original_principal: StrictDecimal = Field(ge=ZERO)
    current_balance: StrictDecimal = Field(ge=ZERO)
    credit_limit: StrictDecimal = Field(default=ZERO, ge=ZERO)
    interest_rate_annual: StrictDecimal = Field(ge=ZERO, lt=ONE)
    monthly_payment: StrictDecimal = Field(ge=ZERO)
    payoff_date: date | None = None
    interest_only_until_date: date | None = None
    fed_deductible_debt_cap_usd: StrictDecimal = Field(default=Decimal("750000.00"), ge=ZERO)
    state_deductible_debt_cap_usd: StrictDecimal = Field(default=Decimal("750000.00"), ge=ZERO)
    used_for_home_improvement: bool = True
    is_arm: bool = False
    arm_reset_date: date | None = None
    arm_post_reset_rate_annual: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_initial_cap: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_periodic_cap: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_lifetime_cap: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_floor_rate: StrictDecimal | None = Field(default=None, ge=ZERO, lt=ONE)
    arm_reset_interval_months: int = Field(default=12, ge=1, le=60)
    sec988_warning_threshold_usd: StrictDecimal = Field(default=Decimal("500.00"), ge=ZERO)


class GenericPropertyTaxConfig(StrictModel):
    """State-agnostic property tax configuration with optional annual assessment cap."""

    current_assessed_value_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    base_tax_rate: StrictDecimal = Field(default=ZERO, ge=ZERO, le=Decimal("0.10"))
    # e.g., 0.02 for CA Prop 13, 0.03 for FL Save Our Homes, None for uncapped CPI growth
    annual_assessment_cap: StrictDecimal | None = Field(default=None, ge=ZERO, le=Decimal("0.20"))
    fixed_parcel_assessments_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    assessments_inflation_curve: InflationCurve = InflationCurve.CPI


class RentalOperationsConfig(StrictModel):
    """Income, OpEx, and depreciation parameters for US or foreign rental properties."""

    placed_in_service_date: date | None = None
    depreciation_years_federal: StrictDecimal = Field(
        default=Decimal("27.5"), gt=ZERO, le=Decimal("50")
    )
    depreciation_years_state: StrictDecimal = Field(
        default=Decimal("27.5"), gt=ZERO, le=Decimal("50")
    )
    land_value_pct: StrictDecimal = Field(default=Decimal("0.20"), ge=ZERO, lt=ONE)
    monthly_gross_rent_native: StrictDecimal = Field(default=ZERO, ge=ZERO)
    vacancy_rate: StrictDecimal = Field(default=Decimal("0.05"), ge=ZERO, lt=ONE)
    annual_opex_native: StrictDecimal = Field(default=ZERO, ge=ZERO)
    rent_inflation_native: StrictDecimal = Field(default=Decimal("0.025"))
    opex_inflation_native: StrictDecimal = Field(default=Decimal("0.030"))
    foreign_income_tax_effective_rate: StrictDecimal = Field(default=ZERO, ge=ZERO, lt=ONE)
    carryforwards_initial: ForeignCarryforwardsConfig = Field(
        default_factory=ForeignCarryforwardsConfig
    )


class RealEstatePropertyConfig(StrictModel):
    """Unified real estate property supporting any property type and multiple loans."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    enabled: bool = True
    property_type: PropertyType = PropertyType.PRIMARY_RESIDENCE
    country_code: str = Field(default="US", pattern=r"^[A-Z]{2}$")
    state_code: str | None = Field(default=None, pattern=r"^[A-Z]{2}$")
    native_currency: str = Field(default="USD", pattern=r"^[A-Z]{3}$")
    purchase_date: date
    purchase_price_native: StrictDecimal = Field(gt=ZERO)
    current_market_value_native: StrictDecimal = Field(gt=ZERO)
    capital_improvements_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    closing_costs_capitalized_native: StrictDecimal = Field(default=ZERO, ge=ZERO)
    acquisition_fx_usd_per_native: StrictDecimal = Field(default=ONE, gt=ZERO)
    home_appreciation_annual: StrictDecimal | None = Field(
        default=None, ge=Decimal("-0.10"), le=Decimal("0.20")
    )
    planned_sale_date: date | None = None
    selling_cost_pct: StrictDecimal = Field(default=Decimal("0.06"), ge=ZERO, le=Decimal("0.20"))
    loans: list[PropertyLoanConfig] = Field(default_factory=list)
    property_tax: GenericPropertyTaxConfig | None = None
    insurance_and_maintenance: InsuranceMaintenanceConfig | None = None
    rental: RentalOperationsConfig | None = None
    fx_assumptions: FxAssumptionsConfig | None = None
    payoff_comparison: PayoffComparisonConfig = Field(default_factory=PayoffComparisonConfig)

    @model_validator(mode="after")
    def _validate_loans(self) -> RealEstatePropertyConfig:
        loan_ids = [ln.id for ln in self.loans]
        if len(loan_ids) != len(set(loan_ids)):
            raise ValueError(f"Loan ids on property {self.id!r} must be unique")
        return self


class AcaOopConfig(StrictModel):
    csr_94: StrictDecimal = Field(ge=ZERO)
    csr_87: StrictDecimal = Field(ge=ZERO)
    csr_73: StrictDecimal = Field(ge=ZERO)
    silver_standard: StrictDecimal = Field(ge=ZERO)


class AcaCoveredCaConfig(StrictModel):
    enabled: bool = True
    employer_coverage_until_year: int | None = Field(default=None, ge=2020, le=2100)
    benchmark_silver_monthly_age40_usd: StrictDecimal = Field(gt=ZERO)
    medical_inflation_spread_over_cpi: StrictDecimal = Field(default=Decimal("0.020"))
    enhanced_8_5_cap_enabled: bool = False
    target_fpl_ceiling_pct: StrictDecimal = Field(default=Decimal("3.90"), gt=ZERO)
    csr_enabled: bool = True
    # None = infer automatically from household.state; True/False = explicit override
    medicaid_expansion: bool | None = None
    estimated_oop_by_csr_tier_usd: AcaOopConfig


AcaMarketplaceConfig = AcaCoveredCaConfig


class WithdrawalOrderConfig(StrictModel):
    pre_59_5_magi_fill: list[str] = Field(min_length=1)
    pre_59_5_zero_magi_cash: list[str] = Field(min_length=1)
    post_59_5_priority: list[str] = Field(min_length=1)


class GuardrailsConfig(StrictModel):
    method: str = "guyton_klinger"
    initial_withdrawal_rate: StrictDecimal = Field(gt=ZERO, lt=ONE)
    upper_guardrail_factor: StrictDecimal = Field(gt=ONE)
    lower_guardrail_factor: StrictDecimal = Field(gt=ZERO, lt=ONE)
    adjustment_pct: StrictDecimal = Field(gt=ZERO, lt=ONE)
    respect_essential_floor: bool = True


class RetirementStrategyConfig(StrictModel):
    withdrawal_order: WithdrawalOrderConfig
    enable_roth_conversion_ladder: bool = True
    roth_ladder_max_marginal_fed_rate: StrictDecimal = Field(
        default=Decimal("0.12"), ge=ZERO, le=ONE
    )
    enable_rule_of_55: bool = False
    enable_72t_sepp: bool = False
    sepp_method: SeppMethod = SeppMethod.FIXED_AMORTIZATION
    guardrails: GuardrailsConfig

    @model_validator(mode="before")
    @classmethod
    def _drop_retired_fields(cls, data: Any) -> Any:
        if isinstance(data, dict) and "roth_ladder_target_years_ahead" in data:
            cleaned = dict(data)
            cleaned.pop("roth_ladder_target_years_ahead", None)
            return cleaned
        return data


class MonteCarloConfig(StrictModel):
    paths: int = Field(ge=100, le=100_000, default=10_000)
    seed: int = 42
    enable_fx_volatility: bool = True
    volatilities: dict[str, StrictDecimal] = Field(min_length=1)


class SimulationAssumptionsConfig(StrictModel):
    start_year: int = Field(ge=2024, le=2100)
    cpi_annual: StrictDecimal = Field(ge=Decimal("-0.05"), le=Decimal("0.20"))
    expected_returns_nominal: dict[str, StrictDecimal] = Field(min_length=1)
    monte_carlo: MonteCarloConfig


class CentsibilityConfig(StrictModel):
    schema_version: int = Field(default=1, ge=1, le=2)
    household: HouseholdConfig
    actual_budget: ActualBudgetConfig | None = None
    spending_categories: SpendingCategoriesConfig = Field(default_factory=SpendingCategoriesConfig)
    accounts: list[AccountConfig] = Field(min_length=1)
    primary_residence_ca: PrimaryResidenceCaConfig | None = None
    foreign_rental_properties: list[ForeignRentalPropertyConfig] = Field(default_factory=list)
    properties: list[RealEstatePropertyConfig] = Field(default_factory=list)
    income_streams: list[IncomeStreamConfig] = Field(default_factory=list)
    aca_covered_ca: AcaCoveredCaConfig
    retirement_strategy: RetirementStrategyConfig
    simulation_assumptions: SimulationAssumptionsConfig

    @model_validator(mode="before")
    @classmethod
    def _accept_generic_top_level_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            d = dict(data)
            if "aca_marketplace" in d and "aca_covered_ca" not in d:
                d["aca_covered_ca"] = d.pop("aca_marketplace")
            return d
        return data

    @property
    def aca_marketplace(self) -> AcaCoveredCaConfig:
        return self.aca_covered_ca

    @model_validator(mode="after")
    def _validate_cross_refs(self) -> CentsibilityConfig:
        member_ids = {m.id for m in self.household.members}
        account_ids = [a.id for a in self.accounts]
        if len(account_ids) != len(set(account_ids)):
            raise ValueError("Account ids must be unique")
        for account in self.accounts:
            if account.owner_id not in member_ids:
                raise ValueError(
                    f"Account {account.id!r} references unknown owner_id {account.owner_id!r}"
                )
        rental_ids = [r.id for r in self.foreign_rental_properties]
        if len(rental_ids) != len(set(rental_ids)):
            raise ValueError("Foreign rental property ids must be unique")
        prop_ids = [p.id for p in self.properties]
        if len(prop_ids) != len(set(prop_ids)):
            raise ValueError("Real estate property ids must be unique")
        inc_ids = [i.id for i in self.income_streams]
        if len(inc_ids) != len(set(inc_ids)):
            raise ValueError("Income stream ids must be unique")
        for stream in self.income_streams:
            if stream.owner_id is not None and stream.owner_id not in member_ids:
                raise ValueError(
                    f"Income stream {stream.id!r} references unknown owner_id {stream.owner_id!r}"
                )
        return self


def load_config(path: Path) -> CentsibilityConfig:
    """Load and strictly validate a YAML planner configuration file."""
    raw_text = path.read_text(encoding="utf-8")
    parsed = yaml.safe_load(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected YAML mapping at top level of {path}")
    return CentsibilityConfig.model_validate(parsed)
