"""Credit-card payment matching, billing-cycle evidence, and double-count guard."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import Literal

from centsibility.domain.expenses.models import AccountKind, BankTransaction, EligibilityStatus
from centsibility.money import ZERO, quantize_cents

_ISSUER_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("chase_card", ("CHASE CREDIT", "CHASE CARD", "CHASE EPAY", "(CHASE)")),
    ("capital_one", ("CAPITAL ONE", "CAPONE", "CAP ONE", "(CAPITAL ONE)")),
    ("discover", ("DISCOVER",)),
    ("citi", ("CITI CARD", "CITI AUTOPAY", "CITICARDS", "CITIBANK", "(CITI)")),
    ("amex", ("AMEX", "AMERICAN EXPRESS")),
)

_ISSUER_LABELS: dict[str, str] = {
    "chase_card": "Chase",
    "capital_one": "Capital One",
    "discover": "Discover",
    "citi": "Citi",
    "amex": "Amex",
}

_ISSUER_SEARCH_HINTS: dict[str, str] = {
    "chase_card": "CHASE",
    "capital_one": "CAPITAL ONE",
    "discover": "DISCOVER",
    "citi": "CITI",
    "amex": "AMEX",
}


def issuer_display_label(issuer_key: str | None) -> str:
    """Human-friendly card issuer label (e.g. 'chase_card' -> 'Chase')."""
    if not issuer_key:
        return "Other Card"
    return _ISSUER_LABELS.get(issuer_key.strip().lower(), issuer_key.replace("_", " ").title())


def infer_cc_issuer_from_description(description: str) -> str | None:
    """Infer a card issuer slug (`chase_card`, `capital_one`, `discover`, `citi`, `amex`)."""
    upper = description.upper()
    for issuer, keywords in _ISSUER_HINTS:
        if any(kw in upper for kw in keywords):
            return issuer
    return None


def infer_cc_issuer(tx: BankTransaction) -> str | None:
    """Infer card issuer from either a checking transaction's description or expense_type."""
    return infer_cc_issuer_from_description(tx.description) or infer_cc_issuer_from_description(
        tx.expense_type
    )


def is_bank_cc_autopay_candidate(
    tx: BankTransaction,
    *,
    cc_autopay_rule_ids: set[str],
) -> bool:
    """Return True if a bank withdrawal looks like a credit-card payment not yet excluded."""
    if tx.is_split_parent:
        return False
    if tx.account_kind is not AccountKind.BANK or tx.withdrawals_usd <= ZERO:
        return False
    if tx.eligible_expense is EligibilityStatus.EXCLUDED:
        return False
    if tx.double_count_status in {"dismissed", "excluded_cc_autopay", "matched_cc_payment"}:
        return False
    exp_l = tx.expense_type.strip().lower()
    return (
        (tx.rule_id is not None and tx.rule_id in cc_autopay_rule_ids)
        or exp_l == "credit card"
        or exp_l.startswith("credit card (")
        or tx.double_count_status == "flagged"
    )


@dataclass(frozen=True)
class DoubleCountSummary:
    """Per-year summary of checking CC autopays overlapping imported card CSVs for same issuer."""

    tax_year: int
    flagged_count: int
    flagged_total_usd: Decimal
    flagged_tx_ids: tuple[str, ...]
    flagged_issuers: tuple[str, ...] = ()


def find_double_count_candidates(
    txs: list[BankTransaction],
    *,
    cc_autopay_rule_ids: set[str],
) -> dict[int, DoubleCountSummary]:
    """Identify checking CC autopays whose specific issuer ALSO has an imported card CSV that year.

    Cards whose CSV was NOT imported (e.g. Discover/Citi when only Chase CSV is imported) are
    never falsely flagged as double-counted.
    """
    imported_issuer_years: set[tuple[int, str]] = set()
    custom_card_years: set[int] = set()
    any_card_years: set[int] = set()
    for tx in txs:
        if tx.is_split_parent or tx.account_kind is not AccountKind.CREDIT_CARD:
            continue
        any_card_years.add(tx.tax_year)
        bank = tx.source_bank.strip().lower()
        if bank in _ISSUER_LABELS:
            imported_issuer_years.add((tx.tax_year, bank))
        else:
            custom_card_years.add(tx.tax_year)

    if not any_card_years:
        return {}

    grouped_ids: dict[int, list[str]] = {}
    grouped_totals: dict[int, Decimal] = {}
    grouped_issuers: dict[int, set[str]] = {}
    for tx in txs:
        if tx.tax_year not in any_card_years:
            continue
        if not is_bank_cc_autopay_candidate(tx, cc_autopay_rule_ids=cc_autopay_rule_ids):
            continue
        issuer = infer_cc_issuer(tx)
        is_overlap = (
            (issuer is not None and (tx.tax_year, issuer) in imported_issuer_years)
            or (issuer is None and tx.tax_year in any_card_years)
            or (tx.tax_year in custom_card_years)
        )
        if not is_overlap:
            continue
        grouped_ids.setdefault(tx.tax_year, []).append(tx.id)
        grouped_totals[tx.tax_year] = quantize_cents(
            grouped_totals.get(tx.tax_year, ZERO) + tx.withdrawals_usd
        )
        grouped_issuers.setdefault(tx.tax_year, set()).add(issuer_display_label(issuer))

    return {
        yr: DoubleCountSummary(
            tax_year=yr,
            flagged_count=len(ids),
            flagged_total_usd=grouped_totals[yr],
            flagged_tx_ids=tuple(ids),
            flagged_issuers=tuple(sorted(grouped_issuers.get(yr, set()))),
        )
        for yr, ids in sorted(grouped_ids.items(), reverse=True)
    }


@dataclass(frozen=True)
class CcPaymentMatchResult:
    """Checking CC autopays matched as transfers against imported credit-card CSVs."""

    exact_matched_tx_ids: tuple[str, ...]
    issuer_matched_tx_ids: tuple[str, ...]
    unmatched_cc_autopay_count: int
    unmatched_cc_autopay_total_usd: Decimal


def _is_card_payment_credit(tx: BankTransaction) -> bool:
    """Return True if a credit-card CSV row is a statement payment credit (`CC Payment`)."""
    return tx.deposits_usd > ZERO and (
        tx.expense_type.strip().lower() == "cc payment"
        or tx.deposit_type.strip().lower() == "cc payment"
    )


def match_checking_cc_payments_to_cards(
    txs: list[BankTransaction],
    *,
    cc_autopay_rule_ids: set[str],
    max_date_gap_days: int = 10,
) -> CcPaymentMatchResult:
    """Match checking-account credit-card payments against imported card CSV statements.

    Pass 1 (Exact — safe even with multiple cards per issuer): checking withdrawal matches an
    imported card `CC Payment` deposit with the exact same cent amount within `±max_date_gap_days`
    (and compatible issuer when detectable).
    Pass 2 (Issuer-only overlap): tracked in `issuer_matched_tx_ids` for informational/banner use
    WITHOUT blind auto-exclusion so a second non-imported card from the same issuer is never lost.
    """
    active = [tx for tx in txs if not tx.is_split_parent]

    # Index card CC Payment deposits by exact cent amount for O(1) lookup per checking withdrawal
    card_payments_by_amount: dict[Decimal, list[BankTransaction]] = {}
    imported_issuer_years: set[tuple[int, str]] = set()
    for tx in active:
        if tx.account_kind is AccountKind.CREDIT_CARD:
            imported_issuer_years.add((tx.tax_year, tx.source_bank.strip().lower()))
            if _is_card_payment_credit(tx):
                card_payments_by_amount.setdefault(tx.deposits_usd, []).append(tx)

    used_card_ids: set[str] = set()
    exact_ids: list[str] = []
    issuer_ids: list[str] = []
    unmatched_count = 0
    unmatched_total = ZERO

    for tx in active:
        if not is_bank_cc_autopay_candidate(tx, cc_autopay_rule_ids=cc_autopay_rule_ids):
            continue

        bank_issuer = infer_cc_issuer(tx)

        # Pass 1: exact cent amount within ±max_date_gap_days against an unused card CC Payment
        matched_card_id: str | None = None
        for card_tx in card_payments_by_amount.get(tx.withdrawals_usd, ()):
            if card_tx.id in used_card_ids:
                continue
            if abs((card_tx.tx_date - tx.tx_date).days) > max_date_gap_days:
                continue
            card_issuer = card_tx.source_bank.strip().lower()
            if bank_issuer is not None and card_issuer != "custom" and card_issuer != bank_issuer:
                continue
            matched_card_id = card_tx.id
            break

        if matched_card_id is not None:
            used_card_ids.add(matched_card_id)
            exact_ids.append(tx.id)
            continue

        # Pass 2: same-issuer credit-card statement exists (flagged for review, not auto-excluded)
        if bank_issuer is not None and (tx.tax_year, bank_issuer) in imported_issuer_years:
            issuer_ids.append(tx.id)
            continue

        unmatched_count += 1
        unmatched_total = quantize_cents(unmatched_total + tx.withdrawals_usd)

    return CcPaymentMatchResult(
        exact_matched_tx_ids=tuple(exact_ids),
        issuer_matched_tx_ids=tuple(issuer_ids),
        unmatched_cc_autopay_count=unmatched_count,
        unmatched_cc_autopay_total_usd=unmatched_total,
    )


@dataclass(frozen=True)
class CcMatchedChargeItem:
    """Single credit-card purchase or merchant refund included in a payment's billing cycle."""

    tx_date: date
    description: str
    expense_type: str
    amount_usd: Decimal
    is_refund: bool = False


@dataclass(frozen=True)
class CcCycleEvidence:
    """Collection of itemized credit-card charges associated with a checking CC payment."""

    card_account_name: str
    window_start: date
    window_end: date
    charge_count: int
    net_charges_usd: Decimal
    is_exact_sum: bool
    category_breakdown: tuple[tuple[str, Decimal], ...]
    charges: tuple[CcMatchedChargeItem, ...]


@dataclass(frozen=True)
class CheckingCcPaymentReviewRow:
    """One Unreviewed checking CC payment row paired with its matched card CSV evidence."""

    tx: BankTransaction
    issuer_key: str
    issuer_label: str
    match_status: Literal["exact_payment", "possible_cycle", "likely_second_card", "no_card_csv"]
    matched_card_account: str = ""
    matched_payment_date: date | None = None
    matched_payment_desc: str = ""
    matched_payment_usd: Decimal | None = None
    cycle_evidence: CcCycleEvidence | None = None
    nearby_payment_hint: str = ""
    suggested_action: Literal["exclude", "skip"] = "skip"
    default_card_label: str = "Credit Card"


@dataclass(frozen=True)
class UnmatchedCcIssuerGroup:
    """Summary and row-level review list of Unreviewed checking CC payments by card issuer."""

    issuer_key: str
    issuer_label: str
    tx_count: int
    total_usd: Decimal
    has_imported_card_csv: bool
    card_csv_tx_count: int = 0
    card_csv_payment_count: int = 0
    card_csv_payment_total_usd: Decimal = ZERO
    search_hint: str = ""
    imported_card_accounts: tuple[str, ...] = ()
    exact_match_count: int = 0
    possible_match_count: int = 0
    likely_second_card_count: int = 0
    rows: tuple[CheckingCcPaymentReviewRow, ...] = ()


def _card_charge_net_usd(tx: BankTransaction) -> Decimal:
    """Signed statement impact of a non-payment card row (+purchase, -refund)."""
    if tx.withdrawals_usd > ZERO:
        return tx.withdrawals_usd
    if tx.deposits_usd > ZERO and not _is_card_payment_credit(tx):
        return -tx.deposits_usd
    return ZERO


def _build_cycle_evidence(
    card_account_name: str,
    window_txs: list[BankTransaction],
    *,
    is_exact_sum: bool,
) -> CcCycleEvidence | None:
    """Summarize a list of credit-card charges into a `CcCycleEvidence` snapshot."""
    if not window_txs:
        return None
    ordered = sorted(window_txs, key=lambda t: (t.tx_date, t.description.lower(), t.id))
    net_total = ZERO
    cat_totals: dict[str, Decimal] = {}
    items: list[CcMatchedChargeItem] = []
    for tx in reversed(ordered):
        signed = _card_charge_net_usd(tx)
        if signed == ZERO:
            continue
        net_total = quantize_cents(net_total + signed)
        cat = tx.expense_type.strip() or "Uncategorized"
        cat_totals[cat] = quantize_cents(cat_totals.get(cat, ZERO) + signed)
        items.append(
            CcMatchedChargeItem(
                tx_date=tx.tx_date,
                description=tx.description,
                expense_type=cat,
                amount_usd=abs(signed),
                is_refund=signed < ZERO,
            )
        )
    if not items:
        return None
    cat_breakdown = tuple(
        sorted(cat_totals.items(), key=lambda kv: (-kv[1], kv[0].lower()))[:5]
    )
    return CcCycleEvidence(
        card_account_name=card_account_name,
        window_start=ordered[0].tx_date,
        window_end=ordered[-1].tx_date,
        charge_count=len(items),
        net_charges_usd=net_total,
        is_exact_sum=is_exact_sum,
        category_breakdown=cat_breakdown,
        charges=tuple(items),
    )


def _find_cycle_charges_for_account(
    card_account_name: str,
    account_charges: list[BankTransaction],
    *,
    target_usd: Decimal,
    anchor_date: date,
    prev_payment_date: date | None,
    require_close_match: bool,
) -> CcCycleEvidence | None:
    """Find the best collection of card charges explaining a checking payment of `target_usd`.

    Checks contiguous date ranges in `[anchor_date - 65d, anchor_date]` (max 42-day span) for an
    exact statement sum, then single-charge exact matches, then the closest billing window.
    """
    earliest = anchor_date - timedelta(days=65)
    in_window = [tx for tx in account_charges if earliest <= tx.tx_date <= anchor_date]
    if not in_window:
        return None

    # Group net spend by date (ascending)
    by_day: dict[date, list[BankTransaction]] = {}
    for tx in in_window:
        if _card_charge_net_usd(tx) != ZERO:
            by_day.setdefault(tx.tx_date, []).append(tx)
    if not by_day:
        return None

    days_sorted = sorted(by_day.items(), key=lambda kv: kv[0])
    n_days = len(days_sorted)
    day_nets = [
        quantize_cents(sum((_card_charge_net_usd(t) for t in d_txs), ZERO))
        for _, d_txs in days_sorted
    ]
    prefix: list[Decimal] = [ZERO]
    for net in day_nets:
        prefix.append(quantize_cents(prefix[-1] + net))

    best_exact: tuple[tuple[Decimal, int, int], int, int] | None = None
    best_close: tuple[tuple[Decimal, int], int, int] | None = None
    penny = Decimal("0.01")

    for i in range(n_days):
        start_d = days_sorted[i][0]
        for j in range(i, n_days):
            end_d = days_sorted[j][0]
            span = (end_d - start_d).days
            if span > 42:
                break
            window_net = quantize_cents(prefix[j + 1] - prefix[i])
            if window_net <= ZERO:
                continue
            diff = abs(window_net - target_usd)
            gap_to_anchor = (anchor_date - end_d).days
            # Statement close typically lands ~0..25 days before payment; ideal cycle is ~28-31d
            if diff <= penny:
                score = (diff, abs(span - 29), abs(gap_to_anchor - 20))
                if best_exact is None or score < best_exact[0]:
                    best_exact = (score, i, j)
            else:
                close_score = (diff, abs(span - 29))
                if best_close is None or close_score < best_close[0]:
                    best_close = (close_score, i, j)

    if best_exact is not None:
        _, i, j = best_exact
        matched_txs = [tx for k in range(i, j + 1) for tx in days_sorted[k][1]]
        return _build_cycle_evidence(card_account_name, matched_txs, is_exact_sum=True)

    # Check if a single purchase in the window matches the exact payment amount
    single_exact = [
        tx
        for tx in in_window
        if tx.withdrawals_usd == target_usd and tx.tx_date >= anchor_date - timedelta(days=60)
    ]
    if single_exact:
        single_exact.sort(key=lambda t: abs((anchor_date - t.tx_date).days))
        return _build_cycle_evidence(card_account_name, [single_exact[0]], is_exact_sum=True)

    # Fallback when no exact sum exists
    if best_close is not None:
        (best_diff, _), i, j = best_close
        tolerance = max(Decimal("25.00"), quantize_cents(target_usd * Decimal("0.12")))
        if best_diff <= tolerance:
            matched_txs = [tx for k in range(i, j + 1) for tx in days_sorted[k][1]]
            return _build_cycle_evidence(card_account_name, matched_txs, is_exact_sum=False)

    if require_close_match:
        return None

    # For verified exact CC Payment rows, always show the card's recent billing-cycle charges
    fallback_start = (
        prev_payment_date
        if prev_payment_date is not None and (anchor_date - prev_payment_date).days <= 65
        else anchor_date - timedelta(days=35)
    )
    cycle_txs = [tx for tx in in_window if tx.tx_date >= fallback_start]
    if not cycle_txs:
        cycle_txs = in_window[-25:]
    return _build_cycle_evidence(card_account_name, cycle_txs, is_exact_sum=False)


def group_unmatched_cc_autopays_by_issuer(
    txs: list[BankTransaction],
    *,
    imported_card_issuers: set[str],
    card_txs_in_scope: list[BankTransaction] | None = None,
    max_date_gap_days: int = 10,
) -> list[UnmatchedCcIssuerGroup]:
    """Group Unreviewed checking `Credit Card` payments by issuer with per-row card evidence."""
    bank_rows_by_issuer: dict[str, list[BankTransaction]] = {}
    for tx in txs:
        if tx.is_split_parent:
            continue
        if (
            tx.account_kind is AccountKind.BANK
            and tx.withdrawals_usd > ZERO
            and tx.eligible_expense is EligibilityStatus.UNREVIEWED
            and tx.expense_type.strip().lower() == "credit card"
        ):
            issuer = infer_cc_issuer(tx) or "other"
            bank_rows_by_issuer.setdefault(issuer, []).append(tx)

    # Index imported card transactions by source_bank and by (source_bank, account_name)
    card_tx_counts: dict[str, int] = {}
    card_pmt_counts: dict[str, int] = {}
    card_pmt_totals: dict[str, Decimal] = {}
    card_payments_by_bank: dict[str, list[BankTransaction]] = {}
    card_charges_by_bank_acct: dict[str, dict[str, list[BankTransaction]]] = {}
    card_pmt_dates_by_acct: dict[tuple[str, str], list[date]] = {}

    for ctx in card_txs_in_scope or []:
        if ctx.is_split_parent or ctx.account_kind is not AccountKind.CREDIT_CARD:
            continue
        sb = ctx.source_bank.strip().lower()
        acct = ctx.account_name.strip() or issuer_display_label(sb)
        card_tx_counts[sb] = card_tx_counts.get(sb, 0) + 1
        card_charges_by_bank_acct.setdefault(sb, {}).setdefault(acct, [])
        if _is_card_payment_credit(ctx):
            card_pmt_counts[sb] = card_pmt_counts.get(sb, 0) + 1
            card_pmt_totals[sb] = quantize_cents(card_pmt_totals.get(sb, ZERO) + ctx.deposits_usd)
            card_payments_by_bank.setdefault(sb, []).append(ctx)
            card_pmt_dates_by_acct.setdefault((sb, acct), []).append(ctx.tx_date)
        elif _card_charge_net_usd(ctx) != ZERO:
            card_charges_by_bank_acct[sb][acct].append(ctx)

    for dates_list in card_pmt_dates_by_acct.values():
        dates_list.sort()

    groups: list[UnmatchedCcIssuerGroup] = []
    for key, bank_txs in bank_rows_by_issuer.items():
        issuer_label = issuer_display_label(None if key == "other" else key)
        has_csv = key in imported_card_issuers
        compat_banks = [key] if key in card_charges_by_bank_acct else []
        if (
            "custom" in card_charges_by_bank_acct
            and "custom" not in compat_banks
            and (key == "other" or not compat_banks)
        ):
            compat_banks.append("custom")

        compat_payments: list[BankTransaction] = [
            p for sb in compat_banks for p in card_payments_by_bank.get(sb, [])
        ]
        compat_accounts: list[tuple[str, str, list[BankTransaction]]] = [
            (sb, acct, chgs)
            for sb in compat_banks
            for acct, chgs in sorted(card_charges_by_bank_acct.get(sb, {}).items())
        ]
        account_names = tuple(acct for _, acct, _ in compat_accounts)

        # Match oldest-to-newest for deterministic 1-to-1 card payment assignment
        bank_ordered = sorted(bank_txs, key=lambda t: (t.tx_date, t.withdrawals_usd, t.id))
        used_payment_ids: set[str] = set()
        review_rows: list[CheckingCcPaymentReviewRow] = []
        exact_cnt = 0
        possible_cnt = 0
        second_cnt = 0

        for btx in bank_ordered:
            default_label = (
                f"Credit Card ({issuer_label} #2)"
                if has_csv and key != "other"
                else (f"Credit Card ({issuer_label})" if key != "other" else "Credit Card")
            )
            if not has_csv or not compat_accounts:
                review_rows.append(
                    CheckingCcPaymentReviewRow(
                        tx=btx,
                        issuer_key=key,
                        issuer_label=issuer_label,
                        match_status="no_card_csv",
                        suggested_action="skip",
                        default_card_label=default_label,
                    )
                )
                continue

            # Pass 1: exact cent-amount match against an unused card CC Payment credit (±10d)
            exact_candidates = [
                p
                for p in compat_payments
                if p.id not in used_payment_ids
                and p.deposits_usd == btx.withdrawals_usd
                and abs((p.tx_date - btx.tx_date).days) <= max_date_gap_days
            ]
            exact_candidates.sort(key=lambda p: (abs((p.tx_date - btx.tx_date).days), p.id))

            if exact_candidates:
                matched_pmt = exact_candidates[0]
                used_payment_ids.add(matched_pmt.id)
                pmt_sb = matched_pmt.source_bank.strip().lower()
                pmt_acct = matched_pmt.account_name.strip() or issuer_label
                prev_dates = [
                    d
                    for d in card_pmt_dates_by_acct.get((pmt_sb, pmt_acct), [])
                    if d < matched_pmt.tx_date
                ]
                prev_dt = prev_dates[-1] if prev_dates else None
                acct_chgs = card_charges_by_bank_acct.get(pmt_sb, {}).get(pmt_acct, [])
                evidence = _find_cycle_charges_for_account(
                    pmt_acct,
                    acct_chgs,
                    target_usd=btx.withdrawals_usd,
                    anchor_date=matched_pmt.tx_date,
                    prev_payment_date=prev_dt,
                    require_close_match=False,
                )
                exact_cnt += 1
                review_rows.append(
                    CheckingCcPaymentReviewRow(
                        tx=btx,
                        issuer_key=key,
                        issuer_label=issuer_label,
                        match_status="exact_payment",
                        matched_card_account=pmt_acct,
                        matched_payment_date=matched_pmt.tx_date,
                        matched_payment_desc=matched_pmt.description,
                        matched_payment_usd=matched_pmt.deposits_usd,
                        cycle_evidence=evidence,
                        suggested_action="exclude",
                        default_card_label=default_label,
                    )
                )
                continue

            # Build nearest imported payment hint within ±14 days for clarity
            nearby_pmts = sorted(
                (
                    p
                    for p in compat_payments
                    if abs((p.tx_date - btx.tx_date).days) <= 14
                ),
                key=lambda p: (
                    abs((p.tx_date - btx.tx_date).days),
                    abs(p.deposits_usd - btx.withdrawals_usd),
                ),
            )
            nearby_hint = ""
            if nearby_pmts:
                np = nearby_pmts[0]
                np_acct = np.account_name.strip() or issuer_label
                nearby_hint = (
                    f"Nearest imported payment: {np.tx_date} "
                    f"(${np.deposits_usd:,.2f} on {np_acct})"
                )

            # Pass 2: check if a collection of charges on any imported account matches this amount
            best_possible: CcCycleEvidence | None = None
            has_any_payment_lines = len(compat_payments) > 0
            for sb, acct, acct_chgs in compat_accounts:
                prev_dates = [
                    d for d in card_pmt_dates_by_acct.get((sb, acct), []) if d < btx.tx_date
                ]
                prev_dt = prev_dates[-1] if prev_dates else None
                cand = _find_cycle_charges_for_account(
                    acct,
                    acct_chgs,
                    target_usd=btx.withdrawals_usd,
                    anchor_date=btx.tx_date,
                    prev_payment_date=prev_dt,
                    require_close_match=True,
                )
                if cand is None:
                    continue
                # When payment lines ARE present in CSV, only treat as possible_cycle if exact sum
                if has_any_payment_lines and not cand.is_exact_sum:
                    continue
                if best_possible is None or (
                    (not best_possible.is_exact_sum and cand.is_exact_sum)
                    or abs(cand.net_charges_usd - btx.withdrawals_usd)
                    < abs(best_possible.net_charges_usd - btx.withdrawals_usd)
                ):
                    best_possible = cand

            if best_possible is not None:
                possible_cnt += 1
                review_rows.append(
                    CheckingCcPaymentReviewRow(
                        tx=btx,
                        issuer_key=key,
                        issuer_label=issuer_label,
                        match_status="possible_cycle",
                        matched_card_account=best_possible.card_account_name,
                        cycle_evidence=best_possible,
                        nearby_payment_hint=nearby_hint,
                        suggested_action="skip",
                        default_card_label=default_label,
                    )
                )
            else:
                second_cnt += 1
                review_rows.append(
                    CheckingCcPaymentReviewRow(
                        tx=btx,
                        issuer_key=key,
                        issuer_label=issuer_label,
                        match_status="likely_second_card",
                        nearby_payment_hint=nearby_hint,
                        suggested_action="skip",
                        default_card_label=default_label,
                    )
                )

        # Display newest payments first in the UI
        review_rows.sort(key=lambda r: (r.tx.tx_date, r.tx.withdrawals_usd), reverse=True)
        total_usd = quantize_cents(sum((t.withdrawals_usd for t in bank_txs), ZERO))
        groups.append(
            UnmatchedCcIssuerGroup(
                issuer_key=key,
                issuer_label=issuer_label,
                tx_count=len(bank_txs),
                total_usd=total_usd,
                has_imported_card_csv=has_csv,
                card_csv_tx_count=card_tx_counts.get(key, 0),
                card_csv_payment_count=card_pmt_counts.get(key, 0),
                card_csv_payment_total_usd=card_pmt_totals.get(key, ZERO),
                search_hint=_ISSUER_SEARCH_HINTS.get(key, ""),
                imported_card_accounts=account_names,
                exact_match_count=exact_cnt,
                possible_match_count=possible_cnt,
                likely_second_card_count=second_cnt,
                rows=tuple(review_rows),
            )
        )

    groups.sort(key=lambda g: (-g.total_usd, g.issuer_label.lower()))
    return groups


def summarize_unmatched_cc_autopays(txs: list[BankTransaction]) -> tuple[int, Decimal]:
    """Return `(count, total_usd)` for Unreviewed checking withdrawals tagged `Credit Card`."""
    count = 0
    total = ZERO
    for tx in txs:
        if tx.is_split_parent:
            continue
        if (
            tx.account_kind is AccountKind.BANK
            and tx.withdrawals_usd > ZERO
            and tx.eligible_expense is EligibilityStatus.UNREVIEWED
            and tx.expense_type.strip().lower() == "credit card"
        ):
            count += 1
            total = quantize_cents(total + tx.withdrawals_usd)
    return (count, total)
