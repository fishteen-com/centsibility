"""Pure-Decimal recurring bills and subscriptions detector over bank/card transactions."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from statistics import median

from centsibility.domain.expenses.merchants import clean_merchant_name
from centsibility.domain.expenses.models import BankTransaction, EligibilityStatus
from centsibility.domain.expenses.taxonomy import normalize_category_key
from centsibility.money import TWELVE, ZERO, quantize_cents

# Categories where bills naturally fluctuate seasonally or step up at renewal
_VARIABLE_BILL_CATEGORIES: frozenset[str] = frozenset(
    {
        "utilities + insurance",
        "utilities & insurance",
        "housing",
        "heloc",
        "property tax",
        "subscriptions",
        "home services",
        "healthcare",
        "pet care",
        "car insurance",
        "car registration",
        "insurance",
        "hoa",
    }
)

# Categories where 2-charge annual/quarterly coincidences are usually incidental spend, not bills
_INCIDENTAL_CATEGORIES: frozenset[str] = frozenset(
    {
        "travel",
        "travel dining",
        "travel transport",
        "travel entertainment",
        "travel shopping",
        "travel lodging",
        "travel groceries",
        "dining",
        "transport",
        "gas / auto",
        "gas & auto",
        "groceries",
    }
)

# Explicit bill/fee/subscription merchant signals that override incidental categories and allow
# larger renewal step-changes (e.g., credit card annual fee increasing from $550 to $795)
_BILL_MERCHANT_KEYWORDS_RE = re.compile(
    r"\b(?:"
    r"annual\s+(?:membership\s+)?fee|membership\s+fee|renewal\s+fee|"
    r"card\s+fee|renewal|subscription|membership|"
    r"insurance|property\s+tax|dmv|registration|hoa|dues|"
    r"mortgage|rent|utility|utilities|internet|wireless|telecom"
    r")\b",
    re.I,
)

# Incidental transit/parking/airport merchant keywords that shouldn't trigger annual/quarterly bills
_INCIDENTAL_MERCHANT_KEYWORDS_RE = re.compile(
    r"\b(?:"
    r"parking|park|garage|toll|fastrak|ezpass|e-zpass|sunpass|"
    r"airport|sfo|lax|jfk|ord|ewr|oak\s+airport|sjc\s+airport|"
    r"uber|lyft|taxi|cab|shuttle|bart|caltrain|muni|metro"
    r")\b",
    re.I,
)


@dataclass(frozen=True)
class RecurringSeries:
    """Detected active recurring bill/subscription with cadence, annual cost, and price trend."""

    merchant: str
    category: str
    spend_bucket: EligibilityStatus
    cadence: str  # 'biweekly' | 'monthly' | 'quarterly' | 'annual'
    cadence_days: int
    occurrences: int
    first_date: date
    last_date: date
    next_expected_date: date
    latest_amount_usd: Decimal
    average_amount_usd: Decimal
    estimated_monthly_usd: Decimal
    estimated_annual_usd: Decimal
    price_delta_usd: Decimal
    price_delta_pct: Decimal | None
    has_price_creep: bool
    is_upcoming_30d: bool
    account_name: str


@dataclass(frozen=True)
class RecurringReport:
    """Complete Recurring Bills & Subscriptions view-model."""

    as_of_date: date
    series: tuple[RecurringSeries, ...]
    upcoming_30d: tuple[RecurringSeries, ...]
    price_creep_alerts: tuple[RecurringSeries, ...]
    total_monthly_usd: Decimal
    total_annual_usd: Decimal
    upcoming_30d_total_usd: Decimal


def _classify_cadence(
    dates: list[date],
    gaps: list[int],
) -> tuple[str, int, Decimal, int] | None:
    """Return `(cadence, nominal_days, periods_per_year, max_stale_days)` if truly periodic."""
    if not gaps:
        return None
    count = len(dates)
    span_days = (dates[-1] - dates[0]).days
    med = float(median(gaps))

    if 11 <= med <= 17 and count >= 4 and span_days >= 42:
        in_band = sum(1 for g in gaps if 10 <= g <= 18)
        if in_band / len(gaps) >= 0.70:
            return ("biweekly", 14, Decimal("26"), 35)

    if 24 <= med <= 36 and count >= 3:
        distinct_months = {(d.year, d.month) for d in dates}
        in_band = sum(1 for g in gaps if 23 <= g <= 38)
        if len(distinct_months) >= 3 and (in_band / len(gaps)) >= 0.65:
            return ("monthly", 30, TWELVE, 50)

    if count == 2:
        if 84 <= med <= 98:
            return ("quarterly", 91, Decimal("4"), 135)
    elif 78 <= med <= 105 and count >= 3:
        in_band = sum(1 for g in gaps if 75 <= g <= 110)
        if in_band / len(gaps) >= 0.70:
            return ("quarterly", 91, Decimal("4"), 135)

    distinct_years = {d.year for d in dates}
    if len(distinct_years) >= 2:
        if count == 2:
            if 358 <= med <= 372:
                return ("annual", 365, Decimal("1"), 410)
        elif 345 <= med <= 385 and count >= 3:
            in_band = sum(1 for g in gaps if 340 <= g <= 390)
            if (in_band / len(gaps)) >= 0.70:
                return ("annual", 365, Decimal("1"), 410)

    return None


def _is_bill_merchant(merchant_text: str) -> bool:
    return bool(_BILL_MERCHANT_KEYWORDS_RE.search(merchant_text))


def _is_incidental_merchant(merchant_text: str) -> bool:
    return bool(_INCIDENTAL_MERCHANT_KEYWORDS_RE.search(merchant_text))


def _is_incidental_false_positive(
    *,
    cadence_name: str,
    count: int,
    gaps: list[int],
    category: str,
    merchant_text: str,
    is_bill_merchant: bool,
) -> bool:
    """Reject coincidental low-frequency visits to incidental travel/parking/dining merchants."""
    if is_bill_merchant or cadence_name not in {"quarterly", "annual"}:
        return False
    cat_key = normalize_category_key(category)
    is_incidental_cat = cat_key in _INCIDENTAL_CATEGORIES
    is_incidental_merch = _is_incidental_merchant(merchant_text)
    if not (is_incidental_cat or is_incidental_merch):
        return False
    # Never treat parking/toll/airport/rideshare as an annual or quarterly recurring bill
    if is_incidental_merch:
        return True
    # For incidental categories (Travel, Dining, Groceries, etc.), require >=3 tightly aligned
    # charges rather than a 2-visit coincidence
    if count < 3:
        return True
    if cadence_name == "annual":
        return not all(355 <= g <= 375 for g in gaps)
    return not all(84 <= g <= 98 for g in gaps)


def _is_amount_consistent(
    amounts: list[Decimal],
    category: str,
    *,
    cadence: str = "monthly",
    is_bill_merchant: bool = False,
) -> bool:
    """Reject sporadic dining/retail with wildly varying bills while allowing real price hikes."""
    med_amt = Decimal(str(median([float(a) for a in amounts])))
    if med_amt <= ZERO:
        return False
    cat_key = normalize_category_key(category)
    is_bill_like = is_bill_merchant or (cat_key in _VARIABLE_BILL_CATEGORIES)
    # Utilities/housing/subscriptions/explicit fees may fluctuate up to 50%; discretionary
    # dining/retail must be tightly fixed (<=15% deviation from median).
    max_dev_ratio = Decimal("0.50") if is_bill_like else Decimal("0.15")
    within = sum(1 for a in amounts if abs(a - med_amt) / med_amt <= max_dev_ratio)
    if (within / len(amounts)) >= 0.75:
        return True

    # Allow a clean price step-change on the latest charge (e.g. [$550, $550, $795] annual fee hike
    # where prior charges were steady and only the newest renewal stepped up/down).
    if len(amounts) >= 3:
        prior = amounts[:-1]
        prior_med = Decimal(str(median([float(a) for a in prior])))
        if prior_med > ZERO:
            prior_within = sum(1 for a in prior if abs(a - prior_med) / prior_med <= max_dev_ratio)
            latest_ratio = amounts[-1] / prior_med
            if (prior_within / len(prior)) >= 0.80 and Decimal("0.50") <= latest_ratio <= Decimal(
                "2.50"
            ):
                return True

    # Allow 2-charge annual/quarterly renewals whose price stepped up/down on the exact renewal
    # window (e.g. credit card annual fee rising from $550 to $795).
    if len(amounts) == 2 and cadence in {"annual", "quarterly"} and amounts[0] > ZERO:
        ratio = amounts[1] / amounts[0]
        if is_bill_like:
            return Decimal("0.50") <= ratio <= Decimal("2.50")
        if amounts[0] >= Decimal("20.00"):
            return Decimal("0.50") <= ratio <= Decimal("2.00")

    return False


def detect_recurring_series(
    txs: list[BankTransaction],
    *,
    as_of_date: date | None = None,
    dismissed_merchants: set[str] | frozenset[str] | None = None,
) -> RecurringReport:
    """Detect active recurring bills and subscriptions from non-excluded withdrawal transactions.

    Filters out one-month dining clusters, irregular retail visits, coincidental travel/parking
    pairs, user-dismissed merchants, and stale merchants that haven't billed recently (never
    fast-forwarding a dead merchant into future upcoming bills).
    """
    eligible = [
        tx
        for tx in txs
        if not tx.is_split_parent
        and tx.withdrawals_usd > ZERO
        and tx.eligible_expense is not EligibilityStatus.EXCLUDED
    ]
    ref_date = as_of_date or (max((tx.tx_date for tx in eligible), default=date.today()))
    dismissed_keys = (
        {m.strip().lower() for m in dismissed_merchants if m and m.strip()}
        if dismissed_merchants
        else set()
    )

    by_merchant: dict[str, list[BankTransaction]] = defaultdict(list)
    for tx in eligible:
        merch = (tx.display_merchant or clean_merchant_name(tx.description)).strip()
        if not merch:
            continue
        merch_key = merch.lower()
        if merch_key in dismissed_keys:
            continue
        by_merchant[merch_key].append(tx)

    detected: list[RecurringSeries] = []
    for group in by_merchant.values():
        if len(group) < 2:
            continue
        ordered = sorted(group, key=lambda t: (t.tx_date, t.id))
        unique_txs = [ordered[0]]
        for tx in ordered[1:]:
            if tx.tx_date != unique_txs[-1].tx_date:
                unique_txs.append(tx)
        if len(unique_txs) < 2:
            continue

        dates = [t.tx_date for t in unique_txs]
        gaps = [(dates[i] - dates[i - 1]).days for i in range(1, len(dates))]
        cadence_info = _classify_cadence(dates, gaps)
        if cadence_info is None:
            continue
        cadence_name, nominal_days, periods_per_year, max_stale_days = cadence_info

        latest_tx = unique_txs[-1]
        # Recency check: skip stale/cancelled merchants that haven't billed within max_stale_days
        days_since_last = (ref_date - latest_tx.tx_date).days
        if days_since_last > max_stale_days:
            continue

        merch_display = (
            latest_tx.display_merchant or clean_merchant_name(latest_tx.description)
        ).strip()
        merch_signal_text = f"{merch_display} {latest_tx.description}"
        bill_merch = _is_bill_merchant(merch_signal_text)

        if _is_incidental_false_positive(
            cadence_name=cadence_name,
            count=len(unique_txs),
            gaps=gaps,
            category=latest_tx.expense_type,
            merchant_text=merch_signal_text,
            is_bill_merchant=bill_merch,
        ):
            continue

        amounts = [t.withdrawals_usd for t in unique_txs]
        if not _is_amount_consistent(
            amounts,
            latest_tx.expense_type,
            cadence=cadence_name,
            is_bill_merchant=bill_merch,
        ):
            continue

        avg_amt = quantize_cents(sum(amounts, ZERO) / Decimal(len(amounts)))
        latest_amt = quantize_cents(latest_tx.withdrawals_usd)
        first_amt = quantize_cents(unique_txs[0].withdrawals_usd)

        est_annual = quantize_cents(latest_amt * periods_per_year)
        est_monthly = quantize_cents(est_annual / TWELVE)

        prior_amounts = amounts[:-1]
        prior_avg = quantize_cents(sum(prior_amounts, ZERO) / Decimal(len(prior_amounts)))
        price_delta = quantize_cents(latest_amt - prior_avg)
        price_delta_pct: Decimal | None = (
            (price_delta / prior_avg).quantize(Decimal("0.0001")) if prior_avg > ZERO else None
        )
        min_creep_occurrences = 2 if cadence_name == "annual" else 3
        has_creep = (
            len(unique_txs) >= min_creep_occurrences
            and prior_avg > ZERO
            and price_delta >= Decimal("1.00")
            and (price_delta / prior_avg) >= Decimal("0.03")
            and latest_amt > first_amt
        )

        # Project next date directly from last_date (never fast-forward dead/stale series)
        next_dt = latest_tx.tx_date + timedelta(days=nominal_days)
        is_upcoming = (ref_date - timedelta(days=5)) <= next_dt <= (ref_date + timedelta(days=30))

        detected.append(
            RecurringSeries(
                merchant=merch_display,
                category=latest_tx.expense_type or "(Uncategorized)",
                spend_bucket=latest_tx.eligible_expense,
                cadence=cadence_name,
                cadence_days=nominal_days,
                occurrences=len(unique_txs),
                first_date=unique_txs[0].tx_date,
                last_date=latest_tx.tx_date,
                next_expected_date=next_dt,
                latest_amount_usd=latest_amt,
                average_amount_usd=avg_amt,
                estimated_monthly_usd=est_monthly,
                estimated_annual_usd=est_annual,
                price_delta_usd=price_delta,
                price_delta_pct=price_delta_pct,
                has_price_creep=has_creep,
                is_upcoming_30d=is_upcoming,
                account_name=latest_tx.account_name,
            )
        )

    detected.sort(key=lambda s: (-s.estimated_annual_usd, s.merchant.lower()))
    upcoming = sorted(
        [s for s in detected if s.is_upcoming_30d],
        key=lambda s: (s.next_expected_date, -s.latest_amount_usd),
    )
    creep = [s for s in detected if s.has_price_creep]

    return RecurringReport(
        as_of_date=ref_date,
        series=tuple(detected),
        upcoming_30d=tuple(upcoming),
        price_creep_alerts=tuple(creep),
        total_monthly_usd=quantize_cents(sum((s.estimated_monthly_usd for s in detected), ZERO)),
        total_annual_usd=quantize_cents(sum((s.estimated_annual_usd for s in detected), ZERO)),
        upcoming_30d_total_usd=quantize_cents(sum((s.latest_amount_usd for s in upcoming), ZERO)),
    )
