"""Pure domain models and enums for Cash Flow / Expense tracking (storage-agnostic)."""

from __future__ import annotations

import enum
import re
from datetime import date

from pydantic import Field, model_validator

from centsibility.config import StrictDecimal, StrictModel
from centsibility.money import ZERO, quantize_cents


class AccountKind(enum.StrEnum):
    BANK = "bank"
    CREDIT_CARD = "credit_card"


class SpendBucket(enum.StrEnum):
    FIXED = "Fixed"
    DISCRETIONARY = "Discretionary"
    MAYBE = "Maybe"
    EXCLUDED = "Excluded"
    UNREVIEWED = "Unreviewed"


# Backward-compatible alias
EligibilityStatus = SpendBucket


class DepositEligibility(enum.StrEnum):
    YES = "Yes"
    MAYBE = "Maybe"
    NO = "No"
    NONE = ""


class RuleDirection(enum.StrEnum):
    WITHDRAWAL = "withdrawal"
    DEPOSIT = "deposit"
    BOTH = "both"


class RuleMatchMode(enum.StrEnum):
    CONTAINS = "contains"
    STARTS_WITH = "starts_with"
    REGEX = "regex"


class ReconciliationBucketKind(enum.StrEnum):
    CATEGORY = "category"
    CREDIT_CARD = "credit_card"


class ReconciliationSourceMode(enum.StrEnum):
    MANUAL = "manual"
    LINKED_EXPENSE_TYPE = "linked_expense_type"


class BankTransaction(StrictModel):
    """Single bank or credit-card cash-flow transaction persisted in SQLite (exact Decimal)."""

    id: str = Field(min_length=1)
    parent_tx_id: str | None = None
    is_split_parent: bool = False
    tax_year: int = Field(ge=1900, le=2100)
    source_bank: str = Field(min_length=1, max_length=64)
    account_name: str = Field(min_length=1, max_length=120)
    account_kind: AccountKind = AccountKind.BANK
    tx_date: date
    description: str = Field(min_length=1, max_length=500)
    display_merchant: str = Field(default="", max_length=120)
    issuer_category: str = Field(default="", max_length=120)
    deposits_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    deposit_type: str = Field(default="", max_length=120)
    eligible_deposit: DepositEligibility = DepositEligibility.NONE
    withdrawals_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    expense_type: str = Field(default="", max_length=120)
    eligible_expense: EligibilityStatus = EligibilityStatus.UNREVIEWED
    is_refund_offset: bool = False
    double_count_status: str = Field(default="", max_length=40)
    comments: str = Field(default="", max_length=500)
    tags: str = Field(default="", max_length=300)
    import_fingerprint: str | None = Field(default=None, max_length=128)
    rule_id: str | None = None
    is_manual_override: bool = False

    @model_validator(mode="after")
    def _validate_transaction(self) -> BankTransaction:
        if self.tax_year != self.tx_date.year:
            raise ValueError(
                f"tax_year ({self.tax_year}) must match tx_date.year ({self.tx_date.year})"
            )
        return self


class CategorizationRule(StrictModel):
    """User-managed auto-tagging rule matching description or issuer_category."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=120)
    priority: int = Field(default=100, ge=1, le=9999)
    source_bank: str | None = Field(default=None, max_length=64)
    account_kind: AccountKind | None = None
    direction: RuleDirection = RuleDirection.BOTH
    match_mode: RuleMatchMode = RuleMatchMode.CONTAINS
    pattern: str = Field(min_length=1, max_length=200)
    match_issuer_category: bool = False
    min_amount_usd: StrictDecimal | None = Field(default=None, ge=ZERO)
    max_amount_usd: StrictDecimal | None = Field(default=None, ge=ZERO)
    expense_type: str | None = Field(default=None, max_length=120)
    eligible_expense: EligibilityStatus | None = None
    deposit_type: str | None = Field(default=None, max_length=120)
    eligible_deposit: DepositEligibility | None = None
    set_merchant: str | None = Field(default=None, max_length=120)
    add_tags: str = Field(default="", max_length=300)
    split_spec_json: str = Field(default="", max_length=2000)
    is_cc_autopay_rule: bool = False
    enabled: bool = True

    @model_validator(mode="after")
    def _validate_rule(self) -> CategorizationRule:
        if self.match_mode is RuleMatchMode.REGEX:
            try:
                re.compile(self.pattern)
            except re.error as exc:
                raise ValueError(f"Invalid regex pattern {self.pattern!r}: {exc}") from exc
        if (
            self.min_amount_usd is not None
            and self.max_amount_usd is not None
            and quantize_cents(self.max_amount_usd) < quantize_cents(self.min_amount_usd)
        ):
            raise ValueError(
                f"max_amount_usd ({self.max_amount_usd}) cannot be less than "
                f"min_amount_usd ({self.min_amount_usd})"
            )
        has_action = any(
            v is not None and v != ""
            for v in (
                self.expense_type,
                self.eligible_expense,
                self.deposit_type,
                self.eligible_deposit,
                self.set_merchant,
                self.add_tags,
                self.split_spec_json,
            )
        )
        if not has_action:
            raise ValueError(
                "Rule must set at least one action (category, spend bucket, "
                "income category, merchant, tags, or split)"
            )
        return self


class MonthlyBudgetTarget(StrictModel):
    """Per-bucket or per-category monthly Flex Budget pacing target with optional rollover."""

    category_key: str = Field(min_length=1, max_length=120)
    label: str = Field(min_length=1, max_length=120)
    monthly_target_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    rollover_enabled: bool = False


class StatementReconciliation(StrictModel):
    """Optional monthly statement ending-balance check per account in Statement Coverage."""

    id: str = Field(min_length=1)
    tax_year: int = Field(ge=1900, le=2100)
    month: int = Field(ge=1, le=12)
    source_bank: str = Field(min_length=1, max_length=64)
    account_name: str = Field(min_length=1, max_length=120)
    statement_ending_balance_usd: StrictDecimal = Field(default=ZERO)
    notes: str = Field(default="", max_length=300)


class AnnualReconciliationItem(StrictModel):
    """Optional annual breakdown/card bucket used to compute residual everyday spending."""

    id: str = Field(min_length=1)
    tax_year: int = Field(ge=1900, le=2100)
    label: str = Field(min_length=1, max_length=120)
    bucket_kind: ReconciliationBucketKind = ReconciliationBucketKind.CATEGORY
    source_mode: ReconciliationSourceMode = ReconciliationSourceMode.MANUAL
    linked_expense_type: str | None = Field(default=None, max_length=120)
    annual_amount_usd: StrictDecimal = Field(default=ZERO, ge=ZERO)
    notes: str = Field(default="", max_length=500)
    sort_order: int = 0


class ExpenseCategoryGroupOverride(StrictModel):
    """User-managed mapping from an expense_type to a parent category group ('' = standalone)."""

    expense_type: str = Field(min_length=1, max_length=120)
    parent_group: str = Field(default="", max_length=120)


class ExpenseCategoryConfig(StrictModel):
    """Persisted user configuration for a node in the expense category tree."""

    category_key: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=120)
    parent_key: str | None = Field(default=None, max_length=120)
    default_bucket: EligibilityStatus | None = None
    is_hidden: bool = False


class TravelTrip(StrictModel):
    """Named out-of-town trip with inclusive date range for travel-expense review."""

    id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=120)
    location: str = Field(default="", max_length=120)
    start_date: date
    end_date: date
    notes: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _validate_dates(self) -> TravelTrip:
        if self.end_date < self.start_date:
            raise ValueError(
                f"end_date ({self.end_date}) cannot be before start_date ({self.start_date})"
            )
        return self


