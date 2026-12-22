"""Strict Pydantic v2 models for UI-managed SQLite plan state (exact Decimal only)."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from pydantic import Field, model_validator

from centsibility.config import (
    AcaCoveredCaConfig,
    AccountConfig,
    ActualBudgetConfig,
    CentsibilityConfig,
    ForeignRentalPropertyConfig,
    HouseholdConfig,
    IncomeStreamConfig,
    InflationCurve,
    LotSelectionStrategy,
    PrimaryResidenceCaConfig,
    RealEstatePropertyConfig,
    RetirementStrategyConfig,
    RothConversionCohortConfig,
    SimulationAssumptionsConfig,
    SpendingBehavior,
    SpendingCategoriesConfig,
    StrictDecimal,
    StrictModel,
    TaxBucket,
)
from centsibility.domain.expenses.models import (
    AccountKind as AccountKind,
)
from centsibility.domain.expenses.models import (
    AnnualReconciliationItem as AnnualReconciliationItem,
)
from centsibility.domain.expenses.models import (
    BankTransaction as BankTransaction,
)
from centsibility.domain.expenses.models import (
    CategorizationRule as CategorizationRule,
)
from centsibility.domain.expenses.models import (
    DepositEligibility as DepositEligibility,
)
from centsibility.domain.expenses.models import (
    EligibilityStatus as EligibilityStatus,
)
from centsibility.domain.expenses.models import (
    ExpenseCategoryConfig as ExpenseCategoryConfig,
)
from centsibility.domain.expenses.models import (
    ExpenseCategoryGroupOverride as ExpenseCategoryGroupOverride,
)
from centsibility.domain.expenses.models import (
    MonthlyBudgetTarget as MonthlyBudgetTarget,
)
from centsibility.domain.expenses.models import (
    ReconciliationBucketKind as ReconciliationBucketKind,
)
from centsibility.domain.expenses.models import (
    ReconciliationSourceMode as ReconciliationSourceMode,
)
from centsibility.domain.expenses.models import (
    RuleDirection as RuleDirection,
)
from centsibility.domain.expenses.models import (
    RuleMatchMode as RuleMatchMode,
)
from centsibility.domain.expenses.models import (
    SpendBucket as SpendBucket,
)
from centsibility.domain.expenses.models import (
    StatementReconciliation as StatementReconciliation,
)
from centsibility.domain.expenses.models import (
    TravelTrip as TravelTrip,
)
from centsibility.domain.liquidity_gate import TaxableLotState
from centsibility.money import ONE, ZERO, quantize_cents
from centsibility.simulation.deterministic import NonHousingSpendingProfile


class SpendingMode(enum.StrEnum):
    ESTIMATOR = "estimator"
    ITEMIZED = "itemized"


class SpendingPeriod(enum.StrEnum):
    MONTHLY = "monthly"
    ANNUAL = "annual"


class ProfileState(StrictModel):
    """Module 1: Household, Social Security, Real Estate, Income, ACA & Assumptions."""

    household: HouseholdConfig
    primary_residence_ca: PrimaryResidenceCaConfig | None = None
    foreign_rental_properties: list[ForeignRentalPropertyConfig] = Field(default_factory=list)
    properties: list[RealEstatePropertyConfig] = Field(default_factory=list)
    income_streams: list[IncomeStreamConfig] = Field(default_factory=list)
    aca_covered_ca: AcaCoveredCaConfig
    retirement_strategy: RetirementStrategyConfig
    simulation_assumptions: SimulationAssumptionsConfig

    @model_validator(mode="after")
    def _validate_unique_rentals(self) -> ProfileState:
        rental_ids = [r.id for r in self.foreign_rental_properties]
        if len(rental_ids) != len(set(rental_ids)):
            raise ValueError("Foreign rental property ids must be unique")
        prop_ids = [p.id for p in self.properties]
        if len(prop_ids) != len(set(prop_ids)):
            raise ValueError("Real estate property ids must be unique")
        return self


class UiAccount(StrictModel):
    """Module 2: Household account and balance managed entirely through the Web UI."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    tax_bucket: TaxBucket
    balance_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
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
    is_closed: bool = False

    @model_validator(mode="after")
    def _validate_weights(self) -> UiAccount:
        for asset, weight in self.asset_class_weights.items():
            if weight < ZERO or weight > ONE:
                raise ValueError(f"Asset weight for {asset!r} must be between 0 and 1")
        total = sum(self.asset_class_weights.values(), ZERO)
        if abs(total - ONE) > Decimal("0.0001"):
            raise ValueError(
                f"Account {self.id!r} asset_class_weights must sum to 1.0, got {total}"
            )
        return self

    def to_account_config(self) -> AccountConfig:
        """Convert to the domain engine's `AccountConfig` without external file bindings."""
        return AccountConfig(
            id=self.id,
            name=self.name,
            actual_account_name=self.name,
            owner_id=self.owner_id,
            tax_bucket=self.tax_bucket,
            brokerage_format=None,
            lot_csv_glob=None,
            lot_selection_strategy=self.lot_selection_strategy,
            ca_treasury_exempt_pct=self.ca_treasury_exempt_pct,
            dividend_yield=self.dividend_yield,
            qualified_dividend_ratio=self.qualified_dividend_ratio,
            rule_of_55_eligible=self.rule_of_55_eligible,
            original_contributions_usd=self.original_contributions_usd,
            conversion_cohorts=list(self.conversion_cohorts),
            ca_hsa_cost_basis_usd=self.ca_hsa_cost_basis_usd,
            annual_turnover_gain_rate=self.annual_turnover_gain_rate,
            unreimbursed_medical_receipts_usd=self.unreimbursed_medical_receipts_usd,
            asset_class_weights=dict(self.asset_class_weights),
        )


class UiTaxLot(StrictModel):
    """Module 3: Individual taxable brokerage lot stored in SQLite."""

    id: str = Field(min_length=1)
    account_id: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    lot_number: str | None = None
    acquired_date: date
    quantity: StrictDecimal = Field(gt=ZERO)
    cost_basis_usd: StrictDecimal = Field(ge=ZERO)
    current_price_usd: StrictDecimal | None = Field(default=None, ge=ZERO)
    current_value_usd: StrictDecimal = Field(ge=ZERO)
    dividend_yield: StrictDecimal | None = Field(default=None, ge=ZERO, le=ONE)

    def dedup_key(self) -> tuple[str, str, str]:
        """Stable per-account deduplication key using (account, symbol, lot_number or spec)."""
        sym = self.symbol.strip().upper()
        cleaned_lot_no = (self.lot_number or "").strip().upper()
        if cleaned_lot_no:
            return (self.account_id, sym, f"lot:{cleaned_lot_no}")
        qty_norm = format(self.quantity.normalize(), "f")
        basis_norm = str(quantize_cents(self.cost_basis_usd))
        spec = f"spec:{self.acquired_date.isoformat()}:{qty_norm}:{basis_norm}"
        return (self.account_id, sym, spec)

    def to_taxable_lot_state(self) -> TaxableLotState:
        return TaxableLotState(
            lot_id=f"{self.account_id}:{self.lot_number or self.id}",
            symbol=self.symbol.upper(),
            acquired_date=self.acquired_date,
            cost_basis=quantize_cents(self.cost_basis_usd),
            market_value=quantize_cents(self.current_value_usd),
        )


class UiPosition(StrictModel):
    """Retirement / non-taxable account holding (ticker + shares, no tax-lot cost basis)."""

    id: str = Field(min_length=1)
    account_id: str = Field(min_length=1)
    symbol: str = Field(min_length=1)
    quantity: StrictDecimal = Field(gt=ZERO)
    current_price_usd: StrictDecimal | None = Field(default=None, ge=ZERO)
    current_value_usd: StrictDecimal = Field(ge=ZERO)

    def dedup_key(self) -> tuple[str, str]:
        """Stable per-account deduplication key using (account_id, SYMBOL)."""
        return (self.account_id, self.symbol.strip().upper())


@dataclass(frozen=True)
class LotMergeSummary:
    """Result summary for deduplicated lot merge / snapshot sync."""

    added: int
    updated: int
    unchanged: int
    removed: int


class SpendingEndOnDateItem(StrictModel):
    """Temporary expense in Quick Monthly Estimator mode (e.g., childcare/tuition)."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    monthly_usd: StrictDecimal = Field(ge=ZERO)
    end_date: date

    @property
    def annual_usd(self) -> Decimal:
        return quantize_cents(self.monthly_usd * Decimal(12))


class SpendingItem(StrictModel):
    """Itemized non-housing spending entry (monthly or annual)."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    behavior: SpendingBehavior
    amount_usd: StrictDecimal = Field(ge=ZERO)
    period: SpendingPeriod = SpendingPeriod.MONTHLY
    inflation_curve: InflationCurve = InflationCurve.CPI
    end_date: date | None = None

    @model_validator(mode="after")
    def _validate_item(self) -> SpendingItem:
        if self.behavior is SpendingBehavior.MANAGED_BY_REAL_ESTATE:
            raise ValueError("Housing items are managed under Primary Residence, not Spending")
        if self.behavior is SpendingBehavior.ENDS_ON_DATE and self.end_date is None:
            raise ValueError("ends_on_date spending item requires end_date")
        return self

    @property
    def annual_usd(self) -> Decimal:
        multiplier = Decimal(12) if self.period is SpendingPeriod.MONTHLY else ONE
        return quantize_cents(self.amount_usd * multiplier)


class SpendingState(StrictModel):
    """Module 4: Monthly Expense Estimator and optional itemized non-housing spending."""

    mode: SpendingMode = SpendingMode.ESTIMATOR
    monthly_essential_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    monthly_healthcare_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    monthly_discretionary_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    monthly_ends_at_retirement_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    ends_on_date_items: list[SpendingEndOnDateItem] = Field(default_factory=list)
    items: list[SpendingItem] = Field(default_factory=list)

    def to_spending_profile(self) -> NonHousingSpendingProfile:
        """Convert UI spending state into exact-Decimal annual `NonHousingSpendingProfile`."""
        if self.mode is SpendingMode.ESTIMATOR:
            essential = quantize_cents(
                (self.monthly_essential_usd + self.monthly_healthcare_usd) * Decimal(12)
            )
            discretionary = quantize_cents(self.monthly_discretionary_usd * Decimal(12))
            ends_ret = quantize_cents(self.monthly_ends_at_retirement_usd * Decimal(12))
            dated = tuple(
                (item.name, item.annual_usd, item.end_date)
                for item in self.ends_on_date_items
                if item.annual_usd > ZERO
            )
            return NonHousingSpendingProfile(
                essential_ongoing_usd=essential,
                discretionary_ongoing_usd=discretionary,
                ends_at_retirement_usd=ends_ret,
                dated_expenses=dated,
            )

        essential = ZERO
        discretionary = ZERO
        ends_ret = ZERO
        dated_list: list[tuple[str, Decimal, date]] = []
        for entry in self.items:
            annual = entry.annual_usd
            if entry.behavior is SpendingBehavior.ESSENTIAL_ONGOING:
                essential = quantize_cents(essential + annual)
            elif entry.behavior is SpendingBehavior.DISCRETIONARY_ONGOING:
                discretionary = quantize_cents(discretionary + annual)
            elif entry.behavior is SpendingBehavior.ENDS_AT_RETIREMENT:
                ends_ret = quantize_cents(ends_ret + annual)
            elif (
                entry.behavior is SpendingBehavior.ENDS_ON_DATE
                and entry.end_date is not None
                and annual > ZERO
            ):
                dated_list.append((entry.name, annual, entry.end_date))
        return NonHousingSpendingProfile(
            essential_ongoing_usd=essential,
            discretionary_ongoing_usd=discretionary,
            ends_at_retirement_usd=ends_ret,
            dated_expenses=tuple(dated_list),
        )

    @property
    def total_monthly_usd(self) -> Decimal:
        profile = self.to_spending_profile()
        annual = (
            profile.essential_ongoing_usd
            + profile.discretionary_ongoing_usd
            + profile.ends_at_retirement_usd
            + sum((amt for _, amt, _ in profile.dated_expenses), ZERO)
        )
        return quantize_cents(annual / Decimal(12))

    @property
    def is_configured(self) -> bool:
        profile = self.to_spending_profile()
        return (
            profile.essential_ongoing_usd > ZERO
            or profile.discretionary_ongoing_usd > ZERO
            or profile.ends_at_retirement_usd > ZERO
            or bool(profile.dated_expenses)
        )


class PlanExportSnapshot(StrictModel):
    """Full validated JSON snapshot for 1-click UI backup and restore."""

    schema_version: int = Field(default=1, ge=1, le=1)
    profile: ProfileState | None = None
    accounts: list[UiAccount] = Field(default_factory=list)
    lots: list[UiTaxLot] = Field(default_factory=list)
    positions: list[UiPosition] = Field(default_factory=list)
    spending: SpendingState | None = None

    @model_validator(mode="after")
    def _validate_integrity(self) -> PlanExportSnapshot:
        acct_ids = [a.id for a in self.accounts]
        if len(acct_ids) != len(set(acct_ids)):
            raise ValueError("Duplicate account IDs found in backup snapshot")
        acct_id_set = set(acct_ids)

        lot_ids = [lot.id for lot in self.lots]
        if len(lot_ids) != len(set(lot_ids)):
            raise ValueError("Duplicate tax lot IDs found in backup snapshot")
        for lot in self.lots:
            if lot.account_id not in acct_id_set:
                raise ValueError(
                    f"Tax lot {lot.id!r} references unknown account_id {lot.account_id!r}"
                )

        pos_ids = [p.id for p in self.positions]
        if len(pos_ids) != len(set(pos_ids)):
            raise ValueError("Duplicate position IDs found in backup snapshot")
        for pos in self.positions:
            if pos.account_id not in acct_id_set:
                raise ValueError(
                    f"Position {pos.id!r} references unknown account_id {pos.account_id!r}"
                )

        if self.spending is not None and self.spending.items:
            item_ids = [item.id for item in self.spending.items]
            if len(item_ids) != len(set(item_ids)):
                raise ValueError("Duplicate spending item IDs found in backup snapshot")
        return self


@dataclass(frozen=True)
class SetupProgress:
    """Tracks completion of the 4 UI data-entry modules for the Dashboard checklist."""

    profile_done: bool
    accounts_done: bool
    lots_count: int
    has_taxable_accounts: bool
    spending_done: bool

    @property
    def lots_done(self) -> bool:
        return (not self.has_taxable_accounts) or (self.lots_count > 0)

    @property
    def required_completed_count(self) -> int:
        flags = (self.profile_done, self.accounts_done, self.spending_done)
        return sum(1 for flag in flags if flag)

    @property
    def total_completed_count(self) -> int:
        return sum(
            1
            for flag in (
                self.profile_done,
                self.accounts_done,
                self.lots_done,
                self.spending_done,
            )
            if flag
        )

    @property
    def is_ready_to_simulate(self) -> bool:
        return self.profile_done and self.accounts_done and self.spending_done

    @property
    def missing_steps(self) -> tuple[str, ...]:
        missing: list[str] = []
        if not self.profile_done:
            missing.append("Household, Home, ACA & Assumptions")
        if not self.accounts_done:
            missing.append("Accounts & Balances")
        if not self.spending_done:
            missing.append("Monthly Expense Estimate / Spending")
        return tuple(missing)


def assemble_domain_config(
    profile: ProfileState,
    accounts: list[UiAccount],
) -> CentsibilityConfig:
    """Build a validated `CentsibilityConfig` purely from UI-stored Profile + Accounts."""
    return CentsibilityConfig(
        schema_version=1,
        household=profile.household,
        actual_budget=ActualBudgetConfig(
            sync_id="ui-managed",
            currency="USD",
            e2ee_secret_name=None,
        ),
        spending_categories=SpendingCategoriesConfig(),
        accounts=[acct.to_account_config() for acct in accounts],
        primary_residence_ca=profile.primary_residence_ca,
        foreign_rental_properties=list(profile.foreign_rental_properties),
        properties=list(profile.properties),
        income_streams=list(profile.income_streams),
        aca_covered_ca=profile.aca_covered_ca,
        retirement_strategy=profile.retirement_strategy,
        simulation_assumptions=profile.simulation_assumptions,
    )
