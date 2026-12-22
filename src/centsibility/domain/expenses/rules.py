"""Categorization rules engine, compiled batch matcher, and 2-step import preview."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from centsibility.domain.expenses.models import (
    AccountKind,
    BankTransaction,
    CategorizationRule,
    DepositEligibility,
    EligibilityStatus,
    RuleDirection,
    RuleMatchMode,
)
from centsibility.domain.expenses.taxonomy import default_bucket_for_category, map_issuer_category
from centsibility.money import ZERO, quantize_cents


@dataclass(frozen=True)
class _StarterRuleSpec:
    """Typed specification for a built-in starter categorization rule."""

    name: str
    priority: int
    pattern: str
    direction: RuleDirection = RuleDirection.BOTH
    account_kind: AccountKind | None = None
    expense_type: str | None = None
    eligible_expense: EligibilityStatus | None = None
    deposit_type: str | None = None
    eligible_deposit: DepositEligibility | None = None
    is_cc_autopay_rule: bool = False


_STARTER_RULE_SPECS: tuple[_StarterRuleSpec, ...] = (
    # Checking CC autopays: tagged as Credit Card (Unreviewed until auto-matched to a card CSV)
    _StarterRuleSpec(
        name="Chase Credit Card Autopay (Checking)",
        priority=10,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="CHASE CREDIT CRD",
        expense_type="Credit Card",
        eligible_expense=EligibilityStatus.UNREVIEWED,
        is_cc_autopay_rule=True,
    ),
    _StarterRuleSpec(
        name="Capital One Autopay (Checking)",
        priority=11,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="CAPITAL ONE",
        expense_type="Credit Card",
        eligible_expense=EligibilityStatus.UNREVIEWED,
        is_cc_autopay_rule=True,
    ),
    _StarterRuleSpec(
        name="Discover Autopay (Checking)",
        priority=12,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="DISCOVER",
        expense_type="Credit Card",
        eligible_expense=EligibilityStatus.UNREVIEWED,
        is_cc_autopay_rule=True,
    ),
    _StarterRuleSpec(
        name="Citi Credit Card Autopay (Checking)",
        priority=13,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="CITI CARD",
        expense_type="Credit Card",
        eligible_expense=EligibilityStatus.UNREVIEWED,
        is_cc_autopay_rule=True,
    ),
    _StarterRuleSpec(
        name="Citi Autopay (Checking)",
        priority=14,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="CITI AUTOPAY",
        expense_type="Credit Card",
        eligible_expense=EligibilityStatus.UNREVIEWED,
        is_cc_autopay_rule=True,
    ),
    _StarterRuleSpec(
        name="Amex Autopay (Checking)",
        priority=15,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="AMEX EPAYMENT",
        expense_type="Credit Card",
        eligible_expense=EligibilityStatus.UNREVIEWED,
        is_cc_autopay_rule=True,
    ),
    # Internal transfers & brokerage moves -> Excluded
    _StarterRuleSpec(
        name="Internal Transfer (To/From Checking)",
        priority=20,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.BOTH,
        pattern="TO CHECKING",
        expense_type="Transfer",
        eligible_expense=EligibilityStatus.EXCLUDED,
        deposit_type="Transfer",
        eligible_deposit=DepositEligibility.NO,
    ),
    _StarterRuleSpec(
        name="Internal Transfer (Savings)",
        priority=21,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.BOTH,
        pattern="SAVINGS",
        expense_type="Transfer",
        eligible_expense=EligibilityStatus.EXCLUDED,
        deposit_type="Transfer",
        eligible_deposit=DepositEligibility.NO,
    ),
    _StarterRuleSpec(
        name="Online Transfer (Checking/Savings)",
        priority=22,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.BOTH,
        pattern="ONLINE TRANSFER",
        expense_type="Transfer",
        eligible_expense=EligibilityStatus.EXCLUDED,
        deposit_type="Transfer",
        eligible_deposit=DepositEligibility.NO,
    ),
    _StarterRuleSpec(
        name="Home Banking Transfer",
        priority=23,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.BOTH,
        pattern="HOME BANKING TRANSFER",
        expense_type="Transfer",
        eligible_expense=EligibilityStatus.EXCLUDED,
        deposit_type="Transfer",
        eligible_deposit=DepositEligibility.NO,
    ),
    _StarterRuleSpec(
        name="HealthEquity HSA (Contribution / Reimbursement)",
        priority=25,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.BOTH,
        pattern="HEALTHEQUITY",
        expense_type="HSA",
        eligible_expense=EligibilityStatus.EXCLUDED,
        deposit_type="HSA",
        eligible_deposit=DepositEligibility.NO,
    ),
    # Income deposits
    _StarterRuleSpec(
        name="Payroll Direct Deposit",
        priority=28,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.DEPOSIT,
        pattern="PAYROLL",
        deposit_type="Paycheck",
        eligible_deposit=DepositEligibility.YES,
    ),
    # Income taxes -> Excluded
    _StarterRuleSpec(
        name="Federal Income Tax (IRS)",
        priority=30,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="IRS TREAS",
        expense_type="Income Tax",
        eligible_expense=EligibilityStatus.EXCLUDED,
    ),
    _StarterRuleSpec(
        name="Federal Tax Payment (USATAXPYMT)",
        priority=31,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="USATAXPYMT",
        expense_type="Income Tax",
        eligible_expense=EligibilityStatus.EXCLUDED,
    ),
    _StarterRuleSpec(
        name="California Income Tax (FTB)",
        priority=32,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="FRANCHISE TAX",
        expense_type="Income Tax",
        eligible_expense=EligibilityStatus.EXCLUDED,
    ),
    # Common Utilities, Internet & Housing bills -> Fixed
    _StarterRuleSpec(
        name="PG&E Utilities (PGANDE ACH)",
        priority=35,
        direction=RuleDirection.WITHDRAWAL,
        pattern="PGANDE",
        expense_type="Utilities + Insurance",
        eligible_expense=EligibilityStatus.FIXED,
    ),
    _StarterRuleSpec(
        name="PG&E Utilities",
        priority=36,
        direction=RuleDirection.WITHDRAWAL,
        pattern="PG&E",
        expense_type="Utilities + Insurance",
        eligible_expense=EligibilityStatus.FIXED,
    ),
    _StarterRuleSpec(
        name="AT&T Internet / Telecom (ACH)",
        priority=37,
        direction=RuleDirection.WITHDRAWAL,
        pattern="ATT -",
        expense_type="Utilities + Insurance",
        eligible_expense=EligibilityStatus.FIXED,
    ),
    _StarterRuleSpec(
        name="AT&T Internet / Telecom",
        priority=38,
        direction=RuleDirection.WITHDRAWAL,
        pattern="AT&T",
        expense_type="Utilities + Insurance",
        eligible_expense=EligibilityStatus.FIXED,
    ),
    _StarterRuleSpec(
        name="Comcast / Xfinity Internet",
        priority=39,
        direction=RuleDirection.WITHDRAWAL,
        pattern="XFINITY",
        expense_type="Utilities + Insurance",
        eligible_expense=EligibilityStatus.FIXED,
    ),
    # Rideshare & delivery: Uber Eats -> Dining before Uber / Lyft -> Transport
    _StarterRuleSpec(
        name="Uber Eats (Dining)",
        priority=40,
        direction=RuleDirection.WITHDRAWAL,
        pattern="UBER EATS",
        expense_type="Dining",
        eligible_expense=EligibilityStatus.DISCRETIONARY,
    ),
    _StarterRuleSpec(
        name="UberEats (Dining)",
        priority=41,
        direction=RuleDirection.WITHDRAWAL,
        pattern="UBEREATS",
        expense_type="Dining",
        eligible_expense=EligibilityStatus.DISCRETIONARY,
    ),
    _StarterRuleSpec(
        name="Uber Rides (Transport)",
        priority=42,
        direction=RuleDirection.WITHDRAWAL,
        pattern="UBER",
        expense_type="Transport",
        eligible_expense=EligibilityStatus.DISCRETIONARY,
    ),
    _StarterRuleSpec(
        name="Lyft Rides (Transport)",
        priority=43,
        direction=RuleDirection.WITHDRAWAL,
        pattern="LYFT",
        expense_type="Transport",
        eligible_expense=EligibilityStatus.DISCRETIONARY,
    ),
    # Third-party payment apps (PayPal, Zelle) -> 3P Payment (Maybe until confirmed)
    _StarterRuleSpec(
        name="PayPal Transfer / Bills",
        priority=46,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="PAYPAL",
        expense_type="3P Payment",
        eligible_expense=EligibilityStatus.MAYBE,
    ),
    _StarterRuleSpec(
        name="Zelle Transfer (Third-Party Payment)",
        priority=47,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="ZELLE",
        expense_type="3P Payment",
        eligible_expense=EligibilityStatus.MAYBE,
    ),
    # Paper Checks -> Maybe (Discretionary) until reviewed
    _StarterRuleSpec(
        name="Paper Check (Needs Review)",
        priority=50,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="CHECK ",
        expense_type="Check",
        eligible_expense=EligibilityStatus.MAYBE,
    ),
)


def build_starter_rules() -> list[CategorizationRule]:
    """Return recommended starter categorization rules for checking + credit-card workflows."""
    return [
        CategorizationRule(
            id=uuid.uuid4().hex,
            name=spec.name,
            priority=spec.priority,
            account_kind=spec.account_kind,
            direction=spec.direction,
            match_mode=RuleMatchMode.CONTAINS,
            pattern=spec.pattern,
            expense_type=spec.expense_type,
            eligible_expense=spec.eligible_expense,
            deposit_type=spec.deposit_type,
            eligible_deposit=spec.eligible_deposit,
            is_cc_autopay_rule=spec.is_cc_autopay_rule,
            enabled=True,
        )
        for spec in _STARTER_RULE_SPECS
    ]


@dataclass(frozen=True)
class _CompiledRule:
    """Pre-normalized rule for fast repeated matching across batches of transactions."""

    rule: CategorizationRule
    source_bank_lower: str
    min_amount_q: Decimal | None
    max_amount_q: Decimal | None
    pattern_lower: str
    compiled_regex: re.Pattern[str] | None
    regex_invalid: bool


class CompiledRuleSet:
    """Pre-sorted and pre-compiled categorization rules for O(1) per-tx setup in batch loops."""

    def __init__(self, compiled: tuple[_CompiledRule, ...]) -> None:
        self._compiled = compiled

    @classmethod
    def from_rules(cls, rules: Sequence[CategorizationRule]) -> CompiledRuleSet:
        ordered = sorted(rules, key=lambda r: (r.priority, r.id))
        entries: list[_CompiledRule] = []
        for rule in ordered:
            if not rule.enabled:
                continue
            compiled_re: re.Pattern[str] | None = None
            regex_invalid = False
            if rule.match_mode is RuleMatchMode.REGEX:
                try:
                    compiled_re = re.compile(rule.pattern, flags=re.IGNORECASE)
                except re.error:
                    regex_invalid = True
            entries.append(
                _CompiledRule(
                    rule=rule,
                    source_bank_lower=(rule.source_bank or "").strip().lower(),
                    min_amount_q=(
                        quantize_cents(rule.min_amount_usd)
                        if rule.min_amount_usd is not None
                        else None
                    ),
                    max_amount_q=(
                        quantize_cents(rule.max_amount_usd)
                        if rule.max_amount_usd is not None
                        else None
                    ),
                    pattern_lower=rule.pattern.lower(),
                    compiled_regex=compiled_re,
                    regex_invalid=regex_invalid,
                )
            )
        return cls(tuple(entries))

    def first_match(self, tx: BankTransaction) -> CategorizationRule | None:
        tx_bank_lower = tx.source_bank.strip().lower()
        for entry in self._compiled:
            if _compiled_rule_matches(entry, tx, tx_bank_lower):
                return entry.rule
        return None


def _compiled_rule_matches(
    entry: _CompiledRule, tx: BankTransaction, tx_bank_lower: str
) -> bool:
    rule = entry.rule
    if entry.source_bank_lower and entry.source_bank_lower != tx_bank_lower:
        return False
    if rule.account_kind is not None and rule.account_kind is not tx.account_kind:
        return False
    if rule.direction is RuleDirection.WITHDRAWAL and tx.withdrawals_usd <= ZERO:
        return False
    if rule.direction is RuleDirection.DEPOSIT and tx.deposits_usd <= ZERO:
        return False

    if entry.min_amount_q is not None or entry.max_amount_q is not None:
        if rule.direction is RuleDirection.WITHDRAWAL:
            tx_amt = quantize_cents(tx.withdrawals_usd)
        elif rule.direction is RuleDirection.DEPOSIT:
            tx_amt = quantize_cents(tx.deposits_usd)
        else:
            tx_amt = quantize_cents(
                tx.withdrawals_usd if tx.withdrawals_usd > ZERO else tx.deposits_usd
            )
        if entry.min_amount_q is not None and tx_amt < entry.min_amount_q:
            return False
        if entry.max_amount_q is not None and tx_amt > entry.max_amount_q:
            return False

    haystack = tx.issuer_category if rule.match_issuer_category else tx.description
    if not haystack:
        return False

    if rule.match_mode is RuleMatchMode.CONTAINS:
        return entry.pattern_lower in haystack.lower()
    if rule.match_mode is RuleMatchMode.STARTS_WITH:
        return haystack.lstrip().lower().startswith(entry.pattern_lower)
    if rule.match_mode is RuleMatchMode.REGEX:
        if entry.regex_invalid or entry.compiled_regex is None:
            return False
        return entry.compiled_regex.search(haystack) is not None
    return False


def rule_matches_transaction(rule: CategorizationRule, tx: BankTransaction) -> bool:
    """Return True if an enabled categorization rule matches the transaction."""
    if not rule.enabled:
        return False
    if rule.source_bank and rule.source_bank.strip().lower() != tx.source_bank.strip().lower():
        return False
    if rule.account_kind is not None and rule.account_kind is not tx.account_kind:
        return False
    if rule.direction is RuleDirection.WITHDRAWAL and tx.withdrawals_usd <= ZERO:
        return False
    if rule.direction is RuleDirection.DEPOSIT and tx.deposits_usd <= ZERO:
        return False

    if rule.min_amount_usd is not None or rule.max_amount_usd is not None:
        if rule.direction is RuleDirection.WITHDRAWAL:
            tx_amt = quantize_cents(tx.withdrawals_usd)
        elif rule.direction is RuleDirection.DEPOSIT:
            tx_amt = quantize_cents(tx.deposits_usd)
        else:
            tx_amt = quantize_cents(
                tx.withdrawals_usd if tx.withdrawals_usd > ZERO else tx.deposits_usd
            )
        if rule.min_amount_usd is not None and tx_amt < quantize_cents(rule.min_amount_usd):
            return False
        if rule.max_amount_usd is not None and tx_amt > quantize_cents(rule.max_amount_usd):
            return False

    haystack = tx.issuer_category if rule.match_issuer_category else tx.description
    if not haystack:
        return False

    pat = rule.pattern
    if rule.match_mode is RuleMatchMode.CONTAINS:
        return pat.lower() in haystack.lower()
    if rule.match_mode is RuleMatchMode.STARTS_WITH:
        return haystack.lstrip().lower().startswith(pat.lower())
    if rule.match_mode is RuleMatchMode.REGEX:
        try:
            return re.search(pat, haystack, flags=re.IGNORECASE) is not None
        except re.error:
            return False
    return False


def apply_rules_to_transaction(
    tx: BankTransaction,
    rules: Sequence[CategorizationRule] | CompiledRuleSet,
    *,
    respect_manual_override: bool = True,
    apply_issuer_fallback: bool = True,
    bucket_overrides: dict[str, EligibilityStatus] | None = None,
) -> tuple[BankTransaction, CategorizationRule | None]:
    """Apply ordered rules to a transaction; returns `(updated_tx, matched_rule)`.

    - Manual overrides are preserved when `respect_manual_override=True`.
    - Pre-tagged credit-card payments (`expense_type == 'CC Payment'` & `Excluded`)
      are preserved so card payment lines are never turned into spending.
    - For unmatched credit-card purchases, maps `issuer_category` (or built-in Uber/Lyft
      detection, falling back to `General`) and assigns the natural SpendBucket
      (`Groceries` -> `Fixed`, `Travel`/`Dining`/`Transport`/`Shopping` -> `Discretionary`).
    """
    if respect_manual_override and tx.is_manual_override:
        return tx, None

    if (
        tx.account_kind is AccountKind.CREDIT_CARD
        and tx.expense_type == "CC Payment"
        and tx.eligible_expense is EligibilityStatus.EXCLUDED
    ):
        return tx, None

    matched_rule: CategorizationRule | None
    if isinstance(rules, CompiledRuleSet):
        matched_rule = rules.first_match(tx)
    else:
        matched_rule = None
        for rule in sorted(rules, key=lambda r: (r.priority, r.id)):
            if rule_matches_transaction(rule, tx):
                matched_rule = rule
                break

    if matched_rule is not None:
        from centsibility.domain.expenses.merchants import clean_merchant_name, merge_tags

        updates: dict[str, object] = {"rule_id": matched_rule.id}
        if matched_rule.set_merchant:
            updates["display_merchant"] = matched_rule.set_merchant.strip()[:120]
        elif not tx.display_merchant:
            updates["display_merchant"] = clean_merchant_name(tx.description)
        if matched_rule.add_tags:
            updates["tags"] = merge_tags(tx.tags, matched_rule.add_tags)
        if tx.withdrawals_usd > ZERO:
            if matched_rule.expense_type is not None:
                updates["expense_type"] = matched_rule.expense_type
            if matched_rule.eligible_expense is not None:
                updates["eligible_expense"] = matched_rule.eligible_expense
            elif (
                matched_rule.expense_type is not None
                and tx.eligible_expense is EligibilityStatus.UNREVIEWED
            ):
                updates["eligible_expense"] = default_bucket_for_category(
                    matched_rule.expense_type, bucket_overrides=bucket_overrides
                )
        if tx.deposits_usd > ZERO:
            if matched_rule.deposit_type is not None:
                updates["deposit_type"] = matched_rule.deposit_type
            if matched_rule.eligible_deposit is not None:
                updates["eligible_deposit"] = matched_rule.eligible_deposit
        # Checking CC autopays are flagged for double-count only when overlapping card CSVs exist
        return tx.model_copy(update=updates), matched_rule

    # Smart fallback for credit-card purchases & returns when no explicit user rule matched
    if apply_issuer_fallback and tx.account_kind is AccountKind.CREDIT_CARD:
        desc_upper = tx.description.upper()
        inferred_cat = tx.expense_type.strip()
        if not inferred_cat:
            if "UBER EATS" in desc_upper or "UBEREATS" in desc_upper:
                inferred_cat = "Dining"
            elif "UBER" in desc_upper or "LYFT" in desc_upper:
                inferred_cat = "Transport"
            else:
                inferred_cat = map_issuer_category(tx.issuer_category) or "General"

        if tx.withdrawals_usd > ZERO:
            bucket = (
                tx.eligible_expense
                if tx.eligible_expense is not EligibilityStatus.UNREVIEWED
                else default_bucket_for_category(inferred_cat, bucket_overrides=bucket_overrides)
            )
            return tx.model_copy(
                update={"expense_type": inferred_cat, "eligible_expense": bucket}
            ), None

        if tx.deposits_usd > ZERO and tx.is_refund_offset and not tx.expense_type:
            return tx.model_copy(
                update={
                    "expense_type": inferred_cat,
                    "eligible_expense": default_bucket_for_category(
                        inferred_cat, bucket_overrides=bucket_overrides
                    ),
                }
            ), None

    return tx, None


def expand_rule_auto_split(
    tx: BankTransaction,
    rule: CategorizationRule,
) -> list[tuple[Decimal, str, EligibilityStatus, str]]:
    """Expand a rule's `split_spec_json` into exact-Decimal `(amount, cat, bucket, note)` tuples.

    Supports percentage (`pct`) or fixed dollar (`amount_usd`) parts. Returns an empty list if
    the rule has no valid split spec or the split cannot be reconciled to the transaction amount.
    """
    import json

    raw = (rule.split_spec_json or "").strip()
    if not raw:
        return []
    total = tx.withdrawals_usd if tx.withdrawals_usd > ZERO else tx.deposits_usd
    if total <= ZERO:
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(items, list) or len(items) < 2:
        return []

    parts: list[tuple[Decimal, str, EligibilityStatus, str]] = []
    running = ZERO
    for idx, item in enumerate(items):
        if not isinstance(item, dict):
            return []
        cat = str(item.get("category") or item.get("expense_type") or tx.expense_type).strip()
        raw_bucket = str(item.get("bucket") or item.get("eligible_expense") or "").strip()
        try:
            bucket = (
                EligibilityStatus(raw_bucket)
                if raw_bucket
                else default_bucket_for_category(cat)
            )
        except ValueError:
            bucket = default_bucket_for_category(cat)
        note = str(item.get("note") or item.get("comments") or f"Auto-split ({rule.name})").strip()

        if "pct" in item and item["pct"] not in (None, ""):
            pct = Decimal(str(item["pct"]))
            if pct <= ZERO:
                return []
            amt = (
                quantize_cents(total - running)
                if idx == len(items) - 1
                else quantize_cents(total * pct / Decimal("100"))
            )
        elif "amount_usd" in item and item["amount_usd"] not in (None, ""):
            amt = quantize_cents(Decimal(str(item["amount_usd"])))
        else:
            return []

        if amt <= ZERO:
            return []
        running = quantize_cents(running + amt)
        parts.append((amt, cat, bucket, note))

    if running != quantize_cents(total):
        return []
    return parts


@dataclass(frozen=True)
class PreviewRow:
    tx: BankTransaction
    matched_rule_name: str | None


@dataclass(frozen=True)
class ImportPreviewSummary:
    detected_format: str
    total_parsed: int
    new_count: int
    duplicate_count: int
    auto_categorized_count: int
    unreviewed_count: int
    skipped_pending_count: int
    total_new_withdrawals_usd: Decimal
    total_new_deposits_usd: Decimal
    new_rows: tuple[PreviewRow, ...]
    warnings: tuple[str, ...]
    payload_json: str


def serialize_transactions_payload(txs: list[BankTransaction]) -> str:
    """Serialize previewed transactions to compact JSON for 2-step form confirmation."""
    return json.dumps([tx.model_dump(mode="json") for tx in txs], separators=(",", ":"))


def deserialize_transactions_payload(payload_json: str) -> list[BankTransaction]:
    """Validate and deserialize a preview payload back into strict BankTransaction models."""
    raw = json.loads(payload_json)
    if not isinstance(raw, list):
        raise ValueError("Invalid transaction import payload.")
    return [BankTransaction.model_validate(item) for item in raw]


def build_import_preview(
    *,
    detected_format: str,
    parsed_transactions: list[BankTransaction],
    existing_fingerprints: set[str],
    rules: list[CategorizationRule],
    existing_credit_card_years: set[int],
    existing_bank_cc_autopay_years: set[int],
    skipped_pending_count: int = 0,
    parser_warnings: tuple[str, ...] = (),
    bucket_overrides: dict[str, EligibilityStatus] | None = None,
) -> ImportPreviewSummary:
    """Deduplicate parsed CSV rows, apply categorization rules, and detect double-count overlaps."""
    warnings = list(parser_warnings)
    new_rows: list[PreviewRow] = []
    duplicate_count = 0
    auto_categorized_count = 0
    unreviewed_count = 0
    total_wdr = ZERO
    total_dep = ZERO

    incoming_card_years: set[int] = set()
    incoming_bank_cc_years: set[int] = set()
    compiled_rules = CompiledRuleSet.from_rules(rules)

    for tx in parsed_transactions:
        if tx.import_fingerprint and tx.import_fingerprint in existing_fingerprints:
            duplicate_count += 1
            continue
        tagged, matched_rule = apply_rules_to_transaction(
            tx, compiled_rules, bucket_overrides=bucket_overrides
        )
        if matched_rule is not None or (
            tagged.eligible_expense is not EligibilityStatus.UNREVIEWED
        ):
            auto_categorized_count += 1
        if (
            tagged.withdrawals_usd > ZERO
            and tagged.eligible_expense is EligibilityStatus.UNREVIEWED
        ):
            unreviewed_count += 1
        total_wdr = quantize_cents(total_wdr + tagged.withdrawals_usd)
        total_dep = quantize_cents(total_dep + tagged.deposits_usd)
        if tagged.account_kind is AccountKind.CREDIT_CARD:
            incoming_card_years.add(tagged.tax_year)
        elif (
            tagged.account_kind is AccountKind.BANK
            and (
                (matched_rule is not None and matched_rule.is_cc_autopay_rule)
                or tagged.expense_type.lower() == "credit card"
            )
        ):
            incoming_bank_cc_years.add(tagged.tax_year)

        new_rows.append(
            PreviewRow(
                tx=tagged,
                matched_rule_name=matched_rule.name if matched_rule is not None else None,
            )
        )

    overlap_years = sorted(
        (incoming_card_years & existing_bank_cc_autopay_years)
        | (incoming_bank_cc_years & existing_credit_card_years)
        | (incoming_card_years & incoming_bank_cc_years)
    )
    if overlap_years:
        years_str = ", ".join(str(y) for y in overlap_years)
        warnings.append(
            f"Double-Count Guard notice: Both credit-card statements and checking-account "
            f"Credit Card autopays exist for {years_str}. You can exclude checking CC autopays "
            f"in one click on the Transactions page so spending is not counted twice."
        )

    payload_json = serialize_transactions_payload([r.tx for r in new_rows])
    return ImportPreviewSummary(
        detected_format=detected_format,
        total_parsed=len(parsed_transactions),
        new_count=len(new_rows),
        duplicate_count=duplicate_count,
        auto_categorized_count=auto_categorized_count,
        unreviewed_count=unreviewed_count,
        skipped_pending_count=skipped_pending_count,
        total_new_withdrawals_usd=total_wdr,
        total_new_deposits_usd=total_dep,
        new_rows=tuple(new_rows),
        warnings=tuple(warnings),
        payload_json=payload_json,
    )


@dataclass(frozen=True)
class RuleImpactRow:
    tx_id: str
    tx_date: str
    account_name: str
    source_bank: str
    description: str
    amount_usd: Decimal
    is_deposit: bool
    before_expense_type: str
    before_eligible_expense: str
    before_deposit_type: str
    before_eligible_deposit: str
    after_expense_type: str
    after_eligible_expense: str
    after_deposit_type: str
    after_eligible_deposit: str
    status: str  # "would_change" | "shadowed" | "manual_protected" | "unchanged"
    shadowed_by_rule_name: str | None = None


@dataclass(frozen=True)
class RuleImpactPreview:
    matched_count: int
    matched_total_usd: Decimal
    would_change_count: int
    would_change_total_usd: Decimal
    unchanged_count: int
    manual_protected_count: int
    shadowed_count: int
    rows: tuple[RuleImpactRow, ...]
    truncated: bool


def _tx_tags_tuple(tx: BankTransaction) -> tuple[str, EligibilityStatus, str, DepositEligibility]:
    return (tx.expense_type, tx.eligible_expense, tx.deposit_type, tx.eligible_deposit)


def preview_rule_impact(
    candidate_rule: CategorizationRule,
    transactions: Sequence[BankTransaction],
    existing_rules: Sequence[CategorizationRule],
    *,
    bucket_overrides: dict[str, EligibilityStatus] | None = None,
    sample_limit: int = 50,
) -> RuleImpactPreview:
    """Dry-run a single draft or edited rule against existing transactions to preview its impact."""
    eval_rule = candidate_rule.model_copy(update={"enabled": True})
    combined_rules = [r for r in existing_rules if r.id != eval_rule.id and r.enabled]
    combined_rules.append(eval_rule)
    compiled_combined = CompiledRuleSet.from_rules(combined_rules)
    compiled_single = CompiledRuleSet.from_rules([eval_rule])

    matched_count = 0
    matched_total_usd = ZERO
    would_change_count = 0
    would_change_total_usd = ZERO
    unchanged_count = 0
    manual_protected_count = 0
    shadowed_count = 0
    impact_rows: list[RuleImpactRow] = []

    for tx in transactions:
        if compiled_single.first_match(tx) is None:
            continue

        is_deposit = tx.withdrawals_usd <= ZERO and tx.deposits_usd > ZERO
        amt = quantize_cents(tx.deposits_usd if is_deposit else tx.withdrawals_usd)
        matched_count += 1
        matched_total_usd = quantize_cents(matched_total_usd + amt)

        shadowed_by: str | None = None
        if tx.is_manual_override:
            status = "manual_protected"
            manual_protected_count += 1
            after_tx = tx
        else:
            winner = compiled_combined.first_match(tx)
            if winner is not None and winner.id != eval_rule.id:
                status = "shadowed"
                shadowed_by = winner.name
                shadowed_count += 1
                after_tx = tx
            else:
                after_tx, _ = apply_rules_to_transaction(
                    tx,
                    compiled_single,
                    respect_manual_override=True,
                    apply_issuer_fallback=False,
                    bucket_overrides=bucket_overrides,
                )
                if _tx_tags_tuple(after_tx) != _tx_tags_tuple(tx):
                    status = "would_change"
                    would_change_count += 1
                    would_change_total_usd = quantize_cents(would_change_total_usd + amt)
                else:
                    status = "unchanged"
                    unchanged_count += 1

        impact_rows.append(
            RuleImpactRow(
                tx_id=tx.id,
                tx_date=tx.tx_date.isoformat(),
                account_name=tx.account_name,
                source_bank=tx.source_bank,
                description=tx.description,
                amount_usd=amt,
                is_deposit=is_deposit,
                before_expense_type=tx.expense_type,
                before_eligible_expense=tx.eligible_expense.value,
                before_deposit_type=tx.deposit_type,
                before_eligible_deposit=tx.eligible_deposit.value,
                after_expense_type=after_tx.expense_type,
                after_eligible_expense=after_tx.eligible_expense.value,
                after_deposit_type=after_tx.deposit_type,
                after_eligible_deposit=after_tx.eligible_deposit.value,
                status=status,
                shadowed_by_rule_name=shadowed_by,
            )
        )

    status_rank = {
        "would_change": 0,
        "shadowed": 1,
        "manual_protected": 2,
        "unchanged": 3,
    }
    impact_rows.sort(key=lambda r: (status_rank.get(r.status, 9), r.tx_date), reverse=False)
    # Within each status group, show most recent transactions first
    grouped_sorted: list[RuleImpactRow] = []
    for st in ("would_change", "shadowed", "manual_protected", "unchanged"):
        part = [r for r in impact_rows if r.status == st]
        part.sort(key=lambda r: r.tx_date, reverse=True)
        grouped_sorted.extend(part)

    truncated = len(grouped_sorted) > sample_limit
    return RuleImpactPreview(
        matched_count=matched_count,
        matched_total_usd=matched_total_usd,
        would_change_count=would_change_count,
        would_change_total_usd=would_change_total_usd,
        unchanged_count=unchanged_count,
        manual_protected_count=manual_protected_count,
        shadowed_count=shadowed_count,
        rows=tuple(grouped_sorted[:sample_limit]),
        truncated=truncated,
    )


@dataclass(frozen=True)
class RerunBucketDelta:
    bucket: str
    before_count: int
    after_count: int
    count_delta: int
    before_usd: Decimal
    after_usd: Decimal
    usd_delta: Decimal


@dataclass(frozen=True)
class RerunTransitionGroup:
    rule_name: str
    before_label: str
    after_label: str
    is_recategorization: bool
    row_count: int
    total_usd: Decimal
    sample_descriptions: tuple[str, ...]


@dataclass(frozen=True)
class RerunDiffRow:
    tx_id: str
    tx_date: str
    account_name: str
    source_bank: str
    description: str
    amount_usd: Decimal
    is_deposit: bool
    before_expense_type: str
    before_eligible_expense: str
    before_deposit_type: str
    before_eligible_deposit: str
    after_expense_type: str
    after_eligible_expense: str
    after_deposit_type: str
    after_eligible_deposit: str
    rule_name: str
    is_recategorization: bool


@dataclass(frozen=True)
class RerunDiffPreview:
    include_all_non_manual: bool
    scope_label: str
    total_evaluated: int
    manual_skipped_count: int
    total_changed_count: int
    total_changed_usd: Decimal
    newly_categorized_count: int
    recategorized_count: int
    bucket_deltas: tuple[RerunBucketDelta, ...]
    transition_groups: tuple[RerunTransitionGroup, ...]
    changed_rows: tuple[RerunDiffRow, ...]
    truncated: bool


def _format_tag_summary(tx: BankTransaction, *, is_deposit: bool) -> str:
    if is_deposit:
        dep_t = tx.deposit_type.strip() or "(Untagged)"
        dep_e = tx.eligible_deposit.value or "None"
        return f"{dep_t} [{dep_e}]"
    exp_t = tx.expense_type.strip() or "(Uncategorized)"
    return f"{exp_t} [{tx.eligible_expense.value}]"


def preview_rerun_rules_diff(
    transactions: Sequence[BankTransaction],
    rules: Sequence[CategorizationRule],
    *,
    include_all_non_manual: bool = False,
    bucket_overrides: dict[str, EligibilityStatus] | None = None,
    sample_limit: int = 100,
) -> RerunDiffPreview:
    """Compute an intelligent dry-run diff before re-running active categorization rules."""
    compiled_rules = CompiledRuleSet.from_rules(rules)
    scope_label = "All Non-Manual Rows" if include_all_non_manual else "Unreviewed Rows"

    total_evaluated = 0
    manual_skipped_count = 0
    total_changed_count = 0
    total_changed_usd = ZERO
    newly_categorized_count = 0
    recategorized_count = 0

    bucket_before_cnt: dict[str, int] = {}
    bucket_after_cnt: dict[str, int] = {}
    bucket_before_usd: dict[str, Decimal] = {}
    bucket_after_usd: dict[str, Decimal] = {}

    groups_acc: dict[
        tuple[str, str, str, bool],
        tuple[int, Decimal, list[str]],
    ] = {}
    diff_rows: list[RerunDiffRow] = []

    for tx in transactions:
        if tx.is_manual_override:
            manual_skipped_count += 1
            continue
        if (
            not include_all_non_manual
            and tx.eligible_expense is not EligibilityStatus.UNREVIEWED
        ):
            continue

        total_evaluated += 1
        new_tx, matched = apply_rules_to_transaction(
            tx,
            compiled_rules,
            respect_manual_override=True,
            apply_issuer_fallback=True,
            bucket_overrides=bucket_overrides,
        )
        if matched is None and new_tx == tx:
            continue
        if _tx_tags_tuple(new_tx) == _tx_tags_tuple(tx):
            continue

        is_deposit = tx.withdrawals_usd <= ZERO and tx.deposits_usd > ZERO
        amt = quantize_cents(tx.deposits_usd if is_deposit else tx.withdrawals_usd)
        rule_name = matched.name if matched is not None else "Issuer Category Fallback"

        if is_deposit:
            is_recat = bool(
                tx.deposit_type.strip()
                or tx.eligible_deposit is not DepositEligibility.NONE
            )
        else:
            is_recat = tx.eligible_expense is not EligibilityStatus.UNREVIEWED

        total_changed_count += 1
        total_changed_usd = quantize_cents(total_changed_usd + amt)
        if is_recat:
            recategorized_count += 1
        else:
            newly_categorized_count += 1

        if not is_deposit:
            b_old = tx.eligible_expense.value
            b_new = new_tx.eligible_expense.value
            bucket_before_cnt[b_old] = bucket_before_cnt.get(b_old, 0) + 1
            bucket_after_cnt[b_new] = bucket_after_cnt.get(b_new, 0) + 1
            bucket_before_usd[b_old] = quantize_cents(bucket_before_usd.get(b_old, ZERO) + amt)
            bucket_after_usd[b_new] = quantize_cents(bucket_after_usd.get(b_new, ZERO) + amt)

        before_lbl = _format_tag_summary(tx, is_deposit=is_deposit)
        after_lbl = _format_tag_summary(new_tx, is_deposit=is_deposit)
        gkey = (rule_name, before_lbl, after_lbl, is_recat)
        prev_cnt, prev_usd, prev_samples = groups_acc.get(gkey, (0, ZERO, []))
        if len(prev_samples) < 3 and tx.description not in prev_samples:
            prev_samples.append(tx.description)
        groups_acc[gkey] = (prev_cnt + 1, quantize_cents(prev_usd + amt), prev_samples)

        diff_rows.append(
            RerunDiffRow(
                tx_id=tx.id,
                tx_date=tx.tx_date.isoformat(),
                account_name=tx.account_name,
                source_bank=tx.source_bank,
                description=tx.description,
                amount_usd=amt,
                is_deposit=is_deposit,
                before_expense_type=tx.expense_type,
                before_eligible_expense=tx.eligible_expense.value,
                before_deposit_type=tx.deposit_type,
                before_eligible_deposit=tx.eligible_deposit.value,
                after_expense_type=new_tx.expense_type,
                after_eligible_expense=new_tx.eligible_expense.value,
                after_deposit_type=new_tx.deposit_type,
                after_eligible_deposit=new_tx.eligible_deposit.value,
                rule_name=rule_name,
                is_recategorization=is_recat,
            )
        )

    bucket_order = ("Fixed", "Discretionary", "Maybe", "Excluded", "Unreviewed")
    bucket_deltas: list[RerunBucketDelta] = []
    for bname in bucket_order:
        bc = bucket_before_cnt.get(bname, 0)
        ac = bucket_after_cnt.get(bname, 0)
        bu = bucket_before_usd.get(bname, ZERO)
        au = bucket_after_usd.get(bname, ZERO)
        if bc != ac or bu != au:
            bucket_deltas.append(
                RerunBucketDelta(
                    bucket=bname,
                    before_count=bc,
                    after_count=ac,
                    count_delta=ac - bc,
                    before_usd=bu,
                    after_usd=au,
                    usd_delta=quantize_cents(au - bu),
                )
            )

    transition_groups = [
        RerunTransitionGroup(
            rule_name=rname,
            before_label=blbl,
            after_label=albl,
            is_recategorization=is_rec,
            row_count=cnt,
            total_usd=usd,
            sample_descriptions=tuple(samples),
        )
        for (rname, blbl, albl, is_rec), (cnt, usd, samples) in groups_acc.items()
    ]
    transition_groups.sort(
        key=lambda g: (not g.is_recategorization, -g.row_count, -g.total_usd, g.rule_name)
    )

    recat_rows = sorted(
        [r for r in diff_rows if r.is_recategorization],
        key=lambda r: r.tx_date,
        reverse=True,
    )
    new_cat_rows = sorted(
        [r for r in diff_rows if not r.is_recategorization],
        key=lambda r: r.tx_date,
        reverse=True,
    )
    ordered_rows = recat_rows + new_cat_rows
    truncated = len(ordered_rows) > sample_limit

    return RerunDiffPreview(
        include_all_non_manual=include_all_non_manual,
        scope_label=scope_label,
        total_evaluated=total_evaluated,
        manual_skipped_count=manual_skipped_count,
        total_changed_count=total_changed_count,
        total_changed_usd=total_changed_usd,
        newly_categorized_count=newly_categorized_count,
        recategorized_count=recategorized_count,
        bucket_deltas=tuple(bucket_deltas),
        transition_groups=tuple(transition_groups),
        changed_rows=tuple(ordered_rows[:sample_limit]),
        truncated=truncated,
    )
