"""Unreviewed merchant grouping and Quick-Triage pattern extraction."""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from centsibility.domain.expenses.models import AccountKind, BankTransaction, EligibilityStatus
from centsibility.money import ZERO, quantize_cents

_VAR_TOKEN_RE = re.compile(
    r"(?:\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b"
    r"|\bcheck\s*#?\s*\d+\b"
    r"|\b(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{4,}\b)",
    flags=re.IGNORECASE,
)
_WS_RE = re.compile(r"\s+")
_GENERIC_BANK_PREFIXES = frozenset(
    {
        "ach debit",
        "ach credit",
        "withdrawal",
        "deposit",
        "debit card",
        "pos",
        "pos purchase",
        "pos debit",
        "ext tfr",
        "check",
    }
)


def _group_key_for_description(description: str) -> str:
    """Build a grouping key by stripping variable dates, check numbers, and reference IDs."""
    cleaned = _VAR_TOKEN_RE.sub(" ", description.strip())
    cleaned = _WS_RE.sub(" ", cleaned).strip(" -*#")
    return cleaned.lower() if len(cleaned) >= 3 else _WS_RE.sub(" ", description.strip()).lower()


def normalize_merchant_pattern(description: str) -> str:
    """Extract a literal contiguous substring safe for `CONTAINS` rule matching.

    Unlike stripping numbers from the middle of a string (which breaks literal `CONTAINS`
    matching when an ID sits between two words), this splits on variable tokens (dates,
    4+ char alphanumeric IDs, check numbers) and selects the best contiguous literal segment
    that actually appears verbatim inside the raw description.
    """
    raw = _WS_RE.sub(" ", description.strip())
    if not raw:
        return ""
    segments = [seg.strip(" -*#") for seg in _VAR_TOKEN_RE.split(raw)]
    usable = [s for s in segments if len(s) >= 3 and s.lower() not in _GENERIC_BANK_PREFIXES]
    if usable:
        # Prefer the first non-generic literal prefix (e.g. 'ACH Debit REMITLY INC') when
        # reasonably descriptive; otherwise fall back to the longest usable literal segment.
        first = usable[0]
        if len(first) >= 6 or len(usable) == 1:
            return first[:60]
        return max(usable, key=len)[:60]
    non_empty = [s for s in segments if len(s) >= 3]
    if non_empty:
        return max(non_empty, key=len)[:60]
    return raw[:60]


def _pick_matching_pattern_for_group(items: list[BankTransaction]) -> str:
    """Pick a clean `CONTAINS` pattern guaranteed to match every transaction in `items`."""
    raw_descs = [_WS_RE.sub(" ", t.description.strip()) for t in items]
    candidate = normalize_merchant_pattern(items[0].description)
    if candidate and all(candidate.lower() in d.lower() for d in raw_descs):
        return candidate

    # Fallback: try every contiguous literal segment of the first description (longest first)
    segments = sorted(
        {
            s
            for seg in _VAR_TOKEN_RE.split(raw_descs[0])
            if len(s := seg.strip(" -*#")) >= 3
        },
        key=len,
        reverse=True,
    )
    for seg in segments:
        if seg.lower() not in _GENERIC_BANK_PREFIXES and all(
            seg.lower() in d.lower() for d in raw_descs
        ):
            return seg[:60]

    # Final fallback: longest word-aligned common prefix across all descriptions in the group
    words_list = [d.split() for d in raw_descs]
    common: list[str] = []
    for idx in range(min(len(w) for w in words_list)):
        tok = words_list[0][idx]
        if all(w[idx].lower() == tok.lower() for w in words_list):
            common.append(tok)
        else:
            break
    if common:
        return " ".join(common)[:60]
    return candidate or raw_descs[0][:60]


@dataclass(frozen=True)
class UnreviewedMerchantGroup:
    """Recurring unreviewed withdrawal group for 1-click Quick-Triage rule creation."""

    suggested_pattern: str
    sample_description: str
    tx_count: int
    total_withdrawals_usd: Decimal
    source_bank: str
    account_kind: AccountKind


def group_unreviewed_withdrawals(
    txs: list[BankTransaction],
    *,
    limit: int = 12,
    exclude_cc_autopays: bool = True,
) -> list[UnreviewedMerchantGroup]:
    """Group Unreviewed withdrawals by normalized merchant, highest spend first.

    Skips checking rows already tagged `Expense Type = Credit Card` by default so Quick-Triage
    stays focused on uncategorized merchants instead of CC payments awaiting card CSVs.
    """
    buckets: dict[tuple[str, str, AccountKind], list[BankTransaction]] = {}
    for tx in txs:
        if tx.is_split_parent:
            continue
        if tx.withdrawals_usd <= ZERO or tx.eligible_expense is not EligibilityStatus.UNREVIEWED:
            continue
        if exclude_cc_autopays and tx.expense_type.strip().lower() == "credit card":
            continue
        gkey = _group_key_for_description(tx.description)
        key = (gkey, tx.source_bank.lower(), tx.account_kind)
        buckets.setdefault(key, []).append(tx)

    groups: list[UnreviewedMerchantGroup] = []
    for (_gkey, bank, kind), items in buckets.items():
        first = items[0]
        total = quantize_cents(sum((t.withdrawals_usd for t in items), ZERO))
        pattern = _pick_matching_pattern_for_group(items)
        groups.append(
            UnreviewedMerchantGroup(
                suggested_pattern=pattern,
                sample_description=first.description,
                tx_count=len(items),
                total_withdrawals_usd=total,
                source_bank=bank,
                account_kind=kind,
            )
        )

    groups.sort(key=lambda g: (-g.total_withdrawals_usd, -g.tx_count, g.suggested_pattern.lower()))
    return groups[:limit]
