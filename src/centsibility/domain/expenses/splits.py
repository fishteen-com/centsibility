"""1-to-N exact-Decimal transaction splitting."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from decimal import Decimal

from centsibility.domain.expenses.models import (
    BankTransaction,
    DepositEligibility,
    EligibilityStatus,
)
from centsibility.money import ZERO, quantize_cents


@dataclass(frozen=True)
class SplitPartInput:
    """Single child leg of a 1-to-N split transaction (exact Decimal)."""

    amount_usd: Decimal
    expense_type: str = ""
    eligible_expense: EligibilityStatus = EligibilityStatus.DISCRETIONARY
    deposit_type: str = ""
    eligible_deposit: DepositEligibility = DepositEligibility.NONE
    is_refund_offset: bool = False
    comments: str = ""


def build_split_children(
    parent: BankTransaction,
    parts: list[SplitPartInput],
) -> list[BankTransaction]:
    """Validate and build child rows preserving the parent's exact Decimal cent sum."""
    if parent.is_split_parent:
        raise ValueError("Transaction is already split. Unsplit it first to re-split.")
    if parent.parent_tx_id is not None:
        raise ValueError("Cannot split a split child row. Unsplit the original parent first.")
    if len(parts) < 2:
        raise ValueError("A split requires at least 2 parts.")

    is_withdrawal = parent.withdrawals_usd > ZERO
    target_total = (
        quantize_cents(parent.withdrawals_usd)
        if is_withdrawal
        else quantize_cents(parent.deposits_usd)
    )
    if target_total <= ZERO:
        raise ValueError("Cannot split a $0.00 transaction.")

    part_sum = ZERO
    for idx, part in enumerate(parts, start=1):
        amt = quantize_cents(part.amount_usd)
        if amt <= ZERO:
            raise ValueError(f"Split part #{idx} amount must be greater than $0.00.")
        part_sum = quantize_cents(part_sum + amt)

    if part_sum != target_total:
        diff = quantize_cents(target_total - part_sum)
        raise ValueError(
            f"Split parts sum to ${part_sum:,.2f}, which must equal parent amount "
            f"${target_total:,.2f} (difference ${diff:,.2f})."
        )

    children: list[BankTransaction] = []
    for idx, part in enumerate(parts, start=1):
        amt = quantize_cents(part.amount_usd)
        note = part.comments.strip()
        if not note and parent.comments:
            note = f"{parent.comments} (split {idx}/{len(parts)})"
        children.append(
            BankTransaction(
                id=uuid.uuid4().hex,
                parent_tx_id=parent.id,
                is_split_parent=False,
                tax_year=parent.tax_year,
                source_bank=parent.source_bank,
                account_name=parent.account_name,
                account_kind=parent.account_kind,
                tx_date=parent.tx_date,
                description=parent.description,
                issuer_category=parent.issuer_category,
                deposits_usd=ZERO if is_withdrawal else amt,
                deposit_type="" if is_withdrawal else (part.deposit_type or parent.deposit_type),
                eligible_deposit=(
                    DepositEligibility.NONE if is_withdrawal else part.eligible_deposit
                ),
                withdrawals_usd=amt if is_withdrawal else ZERO,
                expense_type=part.expense_type.strip(),
                eligible_expense=part.eligible_expense,
                is_refund_offset=part.is_refund_offset if not is_withdrawal else False,
                double_count_status="",
                comments=note[:500],
                import_fingerprint=None,
                rule_id=None,
                is_manual_override=True,
            )
        )
    return children
