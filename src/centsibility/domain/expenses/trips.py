"""Travel trips: date-window review, pre-booked detection, and comment-tag helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal

from centsibility.domain.expenses.categories import resolve_ancestor_chain
from centsibility.domain.expenses.models import (
    BankTransaction,
    EligibilityStatus,
    ExpenseCategoryConfig,
    TravelTrip,
)
from centsibility.domain.expenses.taxonomy import (
    default_parent_for_category,
    display_category,
    normalize_category_key,
)
from centsibility.money import ZERO, quantize_cents

_WS_RE = re.compile(r"\s+")

TRAVEL_EXPENSE_TYPES: tuple[str, ...] = (
    "Travel",
    "Travel Dining",
    "Travel Transport",
    "Travel Entertainment",
    "Travel Shopping",
    "Travel Lodging",
    "Travel Groceries",
)

TRAVEL_CATEGORY_SUGGESTION_MAP: dict[str, str] = {
    "dining": "Travel Dining",
    "restaurants": "Travel Dining",
    "food & drink": "Travel Dining",
    "transport": "Travel Transport",
    "transit": "Travel Transport",
    "parking": "Travel Transport",
    "rideshare": "Travel Transport",
    "gas / auto": "Travel Transport",
    "gas & auto": "Travel Transport",
    "gas": "Travel Transport",
    "entertainment": "Travel Entertainment",
    "shopping": "Travel Shopping",
    "groceries": "Travel Groceries",
    "general": "Travel",
    "": "Travel",
}

# High-confidence categories pre-checked during Trip Review (likely on-trip local charges)
_TRIP_PRESELECT_CATEGORIES: frozenset[str] = frozenset(
    {
        "dining",
        "restaurants",
        "food & drink",
        "transport",
        "transit",
        "parking",
        "rideshare",
        "entertainment",
    }
)

# Recurring home/fixed bills hidden by default during Trip Review unless "Show All" is enabled
_TRIP_RECURRING_FIXED_CATEGORIES: frozenset[str] = frozenset(
    {
        "housing",
        "mortgage",
        "rent",
        "heloc",
        "property tax",
        "property taxes",
        "utilities + insurance",
        "utilities & insurance",
        "utilities",
        "home maintenance",
        "home services",
        "home improvement",
        "healthcare",
        "medical",
        "dental",
        "vision",
        "pet care",
        "car registration",
        "car maintenance",
        "car insurance",
        "auto insurance",
        "car payment",
        "subscriptions",
        "big ticket shopping",
        "big-ticket shopping",
    }
)


def trip_comment_tag(trip_name: str) -> str:
    """Return canonical comment tag `[Trip: <name>]` for searching/linking trip rows."""
    cleaned = " ".join(trip_name.strip().split())
    return f"[Trip: {cleaned}]" if cleaned else ""


def append_trip_comment_tag(existing_comments: str, trip_name: str) -> str:
    """Idempotently append `[Trip: <name>]` to `existing_comments` within 500-char limit."""
    tag = trip_comment_tag(trip_name)
    base = existing_comments.strip()
    if not tag:
        return base[:500]
    if tag.lower() in base.lower():
        return base[:500]
    combined = f"{base} {tag}".strip() if base else tag
    return combined[:500]


def remove_trip_comment_tag(existing_comments: str, trip_name: str) -> str:
    """Remove `[Trip: <name>]` (case-insensitive) from `existing_comments` cleanly."""
    tag = trip_comment_tag(trip_name)
    if not tag or not existing_comments:
        return existing_comments.strip()[:500]
    cleaned = re.sub(re.escape(tag), "", existing_comments, flags=re.IGNORECASE)
    return _WS_RE.sub(" ", cleaned).strip()[:500]


def rename_trip_comment_tag(existing_comments: str, old_name: str, new_name: str) -> str:
    """Replace `[Trip: <old_name>]` with `[Trip: <new_name>]` preserving other comments."""
    old_tag = trip_comment_tag(old_name)
    new_tag = trip_comment_tag(new_name)
    if not old_tag or not new_tag or old_tag.lower() not in existing_comments.lower():
        return existing_comments.strip()[:500]
    without_old = remove_trip_comment_tag(existing_comments, old_name)
    return append_trip_comment_tag(without_old, new_name)


def _has_any_trip_tag(comments: str) -> bool:
    return "[trip:" in comments.lower()


def suggest_travel_category(raw_expense_type: str) -> str:
    """Suggest the natural `Travel ...` category for an everyday expense type."""
    key = normalize_category_key(raw_expense_type)
    if key in TRAVEL_CATEGORY_SUGGESTION_MAP:
        return TRAVEL_CATEGORY_SUGGESTION_MAP[key]
    if default_parent_for_category(raw_expense_type) == "Travel":
        return " ".join(raw_expense_type.strip().split()) or "Travel"
    return "Travel"


def _is_travel_category(
    raw_expense_type: str,
    group_overrides: dict[str, str] | None = None,
    category_configs: dict[str, ExpenseCategoryConfig] | None = None,
) -> bool:
    key = normalize_category_key(raw_expense_type)
    if not key:
        return False
    chain = resolve_ancestor_chain(
        raw_expense_type,
        category_configs=category_configs,
        group_overrides=group_overrides,
    )
    if any(k == "travel" for k, _ in chain):
        return True
    return default_parent_for_category(raw_expense_type) == "Travel"


def _is_excluded_from_trip_review(tx: BankTransaction) -> bool:
    """Exclude split parents, transfers/taxes/CC payments, and checking CC autopays."""
    if tx.is_split_parent:
        return True
    if tx.withdrawals_usd <= ZERO and not (tx.deposits_usd > ZERO and tx.is_refund_offset):
        return True
    if tx.eligible_expense is EligibilityStatus.EXCLUDED:
        return True
    cat_key = normalize_category_key(tx.expense_type)
    if cat_key in {"cc payment", "transfer", "income tax", "hsa", "credit card"}:
        return True
    return cat_key.startswith("credit card (")


def _signed_trip_spend_usd(tx: BankTransaction) -> Decimal:
    """Signed spending impact for a trip row (+withdrawal, -refund offset)."""
    if tx.withdrawals_usd > ZERO:
        return quantize_cents(tx.withdrawals_usd)
    if tx.deposits_usd > ZERO and tx.is_refund_offset:
        return quantize_cents(-tx.deposits_usd)
    return ZERO


_TRAVEL_ISSUER_CATEGORIES: frozenset[str] = frozenset(
    {
        "travel",
        "airfare",
        "lodging",
        "travel/ entertainment",
        "hotels",
        "airlines",
    }
)

_TRAVEL_LODGING_KEYWORDS: tuple[str, ...] = (
    "AIRBNB",
    "VRBO",
    "MARRIOTT",
    "HILTON",
    "HYATT",
    "IHG ",
    "WESTIN",
    "SHERATON",
    "HOLIDAY INN",
    "HAMPTON INN",
    "COURTYARD BY MARRIOTT",
    "RESIDENCE INN",
    "FAIRFIELD INN",
    "FOUR SEASONS",
    "RITZ-CARLTON",
    "WALDORF",
    "KIMPTON",
    "OMNI HOTEL",
    "LOEWS",
    "FAIRMONT",
    "SONDER",
    "VACASA",
    "HOTELS.COM",
    "BOOKING.COM",
    "AGODA",
    "HOTEL",
    "RESORT",
    "LODGE",
    "INN & SUITES",
    "HOSTEL",
)

_TRAVEL_TRANSPORT_KEYWORDS: tuple[str, ...] = (
    "HERTZ",
    "AVIS ",
    "AVIS.COM",
    "ENTERPRISE RENT",
    "NATIONAL CAR",
    "ALAMO RENT",
    "BUDGET RENT",
    "DOLLAR RENT",
    "THRIFTY CAR",
    "SIXT",
    "TURO",
    "AMTRAK",
    "EUROSTAR",
    "BRIGHTLINE",
    "SHINKANSEN",
    "JR PASS",
    "EURAIL",
    "FERRY",
    "AIRPORT PARKING",
    "THE PARKING SPOT",
)

_TRAVEL_FLIGHT_OR_OTA_KEYWORDS: tuple[str, ...] = (
    "UNITED AIR",
    "UNITED 016",
    "DELTA AIR",
    "AMERICAN AIR",
    "SOUTHWEST AIR",
    "SOUTHWES",
    "ALASKA AIR",
    "JETBLUE",
    "HAWAIIAN AIR",
    "SPIRIT AIR",
    "FRONTIER AIR",
    "SUN COUNTRY",
    "AIR CANADA",
    "BRITISH AIR",
    "LUFTHANSA",
    "AIR FRANCE",
    "KLM ",
    "EMIRATES",
    "QATAR AIR",
    "SINGAPORE AIR",
    "ANA AIR",
    "ALL NIPPON",
    "JAPAN AIR",
    "CATHAY PACIFIC",
    "QANTAS",
    "TURKISH AIR",
    "AER LINGUS",
    "IBERIA",
    "SWISS INTL",
    "EVA AIR",
    "KOREAN AIR",
    "VIRGIN ATLANTIC",
    "EXPEDIA",
    "PRICELINE",
    "ORBITZ",
    "TRAVELOCITY",
    "KAYAK.COM",
    "HOPPER.COM",
    "TRIP.COM",
    "CHASE TRAVEL",
    "CAPITAL ONE TRAVEL",
    "AMEX TRAVEL",
    "VIATOR",
    "GETYOURGUIDE",
    "CRUISE",
    "ROYAL CARIBBEAN",
    "NORWEGIAN CRUISE",
    "PRINCESS CRUISE",
    "DISNEY CRUISE",
    "CELEBRITY CRUISE",
)

_TRIP_LOCATION_STOPWORDS: frozenset[str] = frozenset(
    {
        "trip",
        "weekend",
        "vacation",
        "holiday",
        "summer",
        "winter",
        "spring",
        "fall",
        "family",
        "work",
        "visit",
        "tour",
        "united",
        "states",
        "north",
        "south",
        "east",
        "west",
        "city",
        "beach",
        "island",
        "park",
        "county",
        "state",
    }
)


def _extract_trip_destination_tokens(trip: TravelTrip) -> tuple[str, ...]:
    """Extract meaningful destination tokens (>=4 chars) from `trip.location` for booking match."""
    raw = trip.location.strip()
    if not raw:
        return ()
    tokens: list[str] = []
    seen: set[str] = set()
    for part in re.split(r"[^A-Za-z]+", raw):
        low = part.lower()
        if len(low) < 4 or low in _TRIP_LOCATION_STOPWORDS or low in seen:
            continue
        seen.add(low)
        tokens.append(part)
    return tuple(tokens)


def _suggest_prebooked_category(
    tx: BankTransaction,
    *,
    is_travel_cat: bool,
) -> str:
    """Suggest the best Travel subcategory for a pre-booked flight, hotel, rental, or tour."""
    raw_cat = " ".join(tx.expense_type.strip().split())
    cat_key = normalize_category_key(raw_cat)
    if is_travel_cat and cat_key != "travel":
        return raw_cat
    desc_u = tx.description.upper()
    issuer_k = normalize_category_key(tx.issuer_category)
    if issuer_k in {"lodging", "hotels"} or any(kw in desc_u for kw in _TRAVEL_LODGING_KEYWORDS):
        return "Travel Lodging"
    if any(kw in desc_u for kw in _TRAVEL_TRANSPORT_KEYWORDS):
        return "Travel Transport"
    if "VIATOR" in desc_u or "GETYOURGUIDE" in desc_u or cat_key == "entertainment":
        return "Travel Entertainment"
    if is_travel_cat:
        return raw_cat
    return suggest_travel_category(raw_cat)


def _prebooked_timing_label(tx_date: date, trip: TravelTrip) -> tuple[str, int]:
    """Return human timing label and absolute day distance outside `[start_date, end_date]`."""
    if tx_date < trip.start_date:
        days = (trip.start_date - tx_date).days
        return (f"{days} day{'s' if days != 1 else ''} before trip", days)
    days = (tx_date - trip.end_date).days
    return (f"{days} day{'s' if days != 1 else ''} after trip", days)


def _match_prebooked_reason(
    tx: BankTransaction,
    *,
    is_travel_cat: bool,
    dest_tokens: tuple[str, ...],
    search_query: str,
) -> str | None:
    """Return a match reason string if `tx` looks like a pre-booked travel/trip transaction."""
    if search_query:
        q_low = search_query.lower()
        haystack = f"{tx.description} {tx.comments} {tx.issuer_category} {tx.expense_type}".lower()
        return f"Matches '{search_query}'" if q_low in haystack else None

    desc_u = tx.description.upper()
    if any(kw in desc_u for kw in _TRAVEL_LODGING_KEYWORDS):
        return "Lodging booking"
    if any(kw in desc_u for kw in _TRAVEL_FLIGHT_OR_OTA_KEYWORDS):
        return "Flight / travel booking"
    if any(kw in desc_u for kw in _TRAVEL_TRANSPORT_KEYWORDS):
        return "Rental / rail booking"
    if is_travel_cat:
        return "Travel category"
    if normalize_category_key(tx.issuer_category) in _TRAVEL_ISSUER_CATEGORIES:
        return "Card travel category"

    # Destination match (skip fixed recurring home bills so home-city strings never false-match)
    if normalize_category_key(tx.expense_type) not in _TRIP_RECURRING_FIXED_CATEGORIES:
        desc_l = tx.description.lower()
        for tok in dest_tokens:
            if tok.lower() in desc_l:
                return f"Matches '{tok}'"
    return None


@dataclass(frozen=True)
class TripPrebookedCandidate:
    """Untagged flight/hotel/rental/booking outside trip dates that may belong to this trip."""

    tx: BankTransaction
    signed_amount_usd: Decimal
    is_refund: bool
    suggested_expense_type: str
    suggested_eligible_expense: EligibilityStatus
    timing_label: str
    match_reason: str
    days_from_trip: int


@dataclass(frozen=True)
class TripReviewCandidate:
    """Single non-travel transaction during a trip window ready for 1-click re-tagging."""

    tx: BankTransaction
    signed_amount_usd: Decimal
    is_refund: bool
    suggested_expense_type: str
    suggested_eligible_expense: EligibilityStatus
    preselect: bool
    is_recurring_home_bill: bool


@dataclass(frozen=True)
class TripSpendSummary:
    """Overview card / row metrics for a single saved `TravelTrip`."""

    trip: TravelTrip
    days_count: int
    travel_tagged_count: int
    travel_tagged_net_usd: Decimal
    category_breakdown: tuple[tuple[str, Decimal], ...]
    pending_candidate_count: int
    pending_candidate_usd: Decimal
    optional_candidate_count: int


@dataclass(frozen=True)
class TripReviewReport:
    """Full review view-model for one `TravelTrip` (on-trip, pre-booked, and tagged rows)."""

    trip: TravelTrip
    days_count: int
    comment_tag: str
    candidates: tuple[TripReviewCandidate, ...]
    hidden_recurring_count: int
    show_all: bool
    preselected_count: int
    preselected_total_usd: Decimal
    already_travel_txs: tuple[BankTransaction, ...]
    already_travel_net_usd: Decimal
    category_breakdown: tuple[tuple[str, Decimal], ...]
    prebooked_candidates: tuple[TripPrebookedCandidate, ...] = ()
    prebooked_lookback_days: int = 180
    prebooked_search: str = ""
    dismissed_count: int = 0


def summarize_travel_trips(
    trips: list[TravelTrip],
    txs: list[BankTransaction],
    *,
    group_overrides: dict[str, str] | None = None,
    dismissed_by_trip: dict[str, set[str]] | None = None,
) -> list[TripSpendSummary]:
    """Compute per-trip tagged totals (strictly `[Trip: <name>]`) and pending review counts."""
    eligible_txs = [tx for tx in txs if not _is_excluded_from_trip_review(tx)]
    summaries: list[TripSpendSummary] = []

    for trip in trips:
        tag_lower = trip_comment_tag(trip.name).lower()
        days_count = (trip.end_date - trip.start_date).days + 1
        dismissed_ids = (dismissed_by_trip or {}).get(trip.id, set())

        travel_count = 0
        travel_net = ZERO
        cat_totals: dict[str, Decimal] = {}
        pending_count = 0
        pending_usd = ZERO
        optional_count = 0
        has_in_window_tagged = False
        dismissed_seen = 0

        for tx in eligible_txs:
            in_window = trip.start_date <= tx.tx_date <= trip.end_date
            has_tag = bool(tag_lower and tag_lower in tx.comments.lower())
            if not in_window and not has_tag:
                continue

            signed = _signed_trip_spend_usd(tx)
            if has_tag:
                travel_count += 1
                travel_net = quantize_cents(travel_net + signed)
                cat_label = display_category(tx.expense_type)
                cat_totals[cat_label] = quantize_cents(cat_totals.get(cat_label, ZERO) + signed)
                if in_window:
                    has_in_window_tagged = True
            elif in_window:
                if tx.id in dismissed_ids:
                    dismissed_seen += 1
                    continue
                cat_key = normalize_category_key(tx.expense_type)
                is_other_trip = _has_any_trip_tag(tx.comments)
                is_untagged_travel = _is_travel_category(tx.expense_type, group_overrides)
                if not is_other_trip and (
                    is_untagged_travel or cat_key in _TRIP_PRESELECT_CATEGORIES
                ):
                    pending_count += 1
                    pending_usd = quantize_cents(pending_usd + signed)
                elif cat_key not in _TRIP_RECURRING_FIXED_CATEGORIES:
                    optional_count += 1

        # Mirror build_trip_review_report: once on-trip rows are tagged or dismissed,
        # leftovers are no longer auto-preselected, so treat them as optional rather than pending.
        if has_in_window_tagged or dismissed_seen > 0:
            optional_count += pending_count
            pending_count = 0
            pending_usd = ZERO

        breakdown = tuple(sorted(cat_totals.items(), key=lambda kv: (-kv[1], kv[0].lower())))
        summaries.append(
            TripSpendSummary(
                trip=trip,
                days_count=days_count,
                travel_tagged_count=travel_count,
                travel_tagged_net_usd=travel_net,
                category_breakdown=breakdown,
                pending_candidate_count=pending_count,
                pending_candidate_usd=pending_usd,
                optional_candidate_count=optional_count,
            )
        )

    return summaries


def build_trip_review_report(
    trip: TravelTrip,
    txs: list[BankTransaction],
    *,
    show_all: bool = False,
    group_overrides: dict[str, str] | None = None,
    lookback_days: int = 180,
    post_trip_days: int = 14,
    prebooked_search: str = "",
    dismissed_tx_ids: set[str] | None = None,
) -> TripReviewReport:
    """Build on-trip candidates, pre-booked flight/lodging candidates, and tagged trip rows."""
    tag = trip_comment_tag(trip.name)
    tag_lower = tag.lower()
    dismissed = dismissed_tx_ids or set()
    days_count = (trip.end_date - trip.start_date).days + 1
    safe_lookback = max(1, lookback_days)
    safe_post = max(0, post_trip_days)
    pre_window_start = trip.start_date - timedelta(days=safe_lookback)
    pre_window_end = trip.end_date + timedelta(days=safe_post)
    clean_search = prebooked_search.strip()
    dest_tokens = _extract_trip_destination_tokens(trip)

    already_travel: list[BankTransaction] = []
    already_net = ZERO
    cat_totals: dict[str, Decimal] = {}
    candidates: list[TripReviewCandidate] = []
    prebooked: list[TripPrebookedCandidate] = []
    hidden_recurring = 0
    dismissed_seen = 0

    for tx in txs:
        if _is_excluded_from_trip_review(tx):
            continue
        in_window = trip.start_date <= tx.tx_date <= trip.end_date
        has_tag = bool(tag_lower and tag_lower in tx.comments.lower())
        signed = _signed_trip_spend_usd(tx)

        if has_tag:
            already_travel.append(tx)
            already_net = quantize_cents(already_net + signed)
            cat_label = display_category(tx.expense_type)
            cat_totals[cat_label] = quantize_cents(cat_totals.get(cat_label, ZERO) + signed)
            continue

        if tx.id in dismissed:
            dismissed_seen += 1
            continue

        if in_window:
            cat_key = normalize_category_key(tx.expense_type)
            is_recurring = cat_key in _TRIP_RECURRING_FIXED_CATEGORIES
            if is_recurring and not show_all:
                hidden_recurring += 1
                continue

            is_other_trip = _has_any_trip_tag(tx.comments)
            is_untagged_travel = _is_travel_category(tx.expense_type, group_overrides)
            preselect = (not is_other_trip) and (
                is_untagged_travel or cat_key in _TRIP_PRESELECT_CATEGORIES
            )
            suggested_cat = (
                " ".join(tx.expense_type.strip().split())
                if is_untagged_travel
                else suggest_travel_category(tx.expense_type)
            )
            candidates.append(
                TripReviewCandidate(
                    tx=tx,
                    signed_amount_usd=signed,
                    is_refund=signed < ZERO,
                    suggested_expense_type=suggested_cat,
                    suggested_eligible_expense=EligibilityStatus.DISCRETIONARY,
                    preselect=preselect,
                    is_recurring_home_bill=is_recurring,
                )
            )
            continue

        # Outside [start_date, end_date]: check untagged pre-booked flights/hotels/late charges
        if pre_window_start <= tx.tx_date <= pre_window_end and not _has_any_trip_tag(
            tx.comments
        ):
            is_travel_cat = _is_travel_category(tx.expense_type, group_overrides)
            reason = _match_prebooked_reason(
                tx,
                is_travel_cat=is_travel_cat,
                dest_tokens=dest_tokens,
                search_query=clean_search,
            )
            if reason is not None:
                timing_lbl, dist_days = _prebooked_timing_label(tx.tx_date, trip)
                prebooked.append(
                    TripPrebookedCandidate(
                        tx=tx,
                        signed_amount_usd=signed,
                        is_refund=signed < ZERO,
                        suggested_expense_type=_suggest_prebooked_category(
                            tx, is_travel_cat=is_travel_cat
                        ),
                        suggested_eligible_expense=EligibilityStatus.DISCRETIONARY,
                        timing_label=timing_lbl,
                        match_reason=reason,
                        days_from_trip=dist_days,
                    )
                )

    # Stop auto-pre-selecting leftovers once on-trip rows are tagged or dismissed
    has_in_window_tagged = any(
        trip.start_date <= t.tx_date <= trip.end_date for t in already_travel
    )
    if has_in_window_tagged or dismissed_seen > 0:
        candidates = [
            TripReviewCandidate(
                tx=c.tx,
                signed_amount_usd=c.signed_amount_usd,
                is_refund=c.is_refund,
                suggested_expense_type=c.suggested_expense_type,
                suggested_eligible_expense=c.suggested_eligible_expense,
                preselect=False,
                is_recurring_home_bill=c.is_recurring_home_bill,
            )
            for c in candidates
        ]

    # Sort candidates: pre-checked high-confidence rows first, then by date & amount
    candidates.sort(
        key=lambda c: (
            0 if c.preselect else (2 if c.is_recurring_home_bill else 1),
            c.tx.tx_date,
            -abs(c.signed_amount_usd),
            c.tx.id,
        )
    )
    prebooked.sort(
        key=lambda p: (p.days_from_trip, p.tx.tx_date, -abs(p.signed_amount_usd), p.tx.id)
    )
    already_travel.sort(key=lambda t: (t.tx_date, t.description.lower(), t.id))

    preselected = [c for c in candidates if c.preselect]
    preselected_total = quantize_cents(sum((c.signed_amount_usd for c in preselected), ZERO))
    breakdown = tuple(sorted(cat_totals.items(), key=lambda kv: (-kv[1], kv[0].lower())))

    return TripReviewReport(
        trip=trip,
        days_count=days_count,
        comment_tag=tag,
        candidates=tuple(candidates),
        hidden_recurring_count=hidden_recurring,
        show_all=show_all,
        preselected_count=len(preselected),
        preselected_total_usd=preselected_total,
        already_travel_txs=tuple(already_travel),
        already_travel_net_usd=already_net,
        category_breakdown=breakdown,
        prebooked_candidates=tuple(prebooked),
        prebooked_lookback_days=safe_lookback,
        prebooked_search=clean_search,
        dismissed_count=dismissed_seen,
    )
