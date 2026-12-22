"""Expense & deposit category taxonomy, default buckets, scopes, and built-in hierarchy."""

from __future__ import annotations

import re

from centsibility.domain.expenses.models import EligibilityStatus

# Core categories from the household spreadsheet + standard credit-card merchant categories
STARTER_EXPENSE_TYPES: tuple[str, ...] = (
    "Housing",
    "HELOC",
    "Property Tax",
    "Utilities + Insurance",
    "Groceries",
    "Healthcare",
    "Home Maintenance",
    "Home Services",
    "Home Improvement",
    "Gas / Auto",
    "Car Registration",
    "Car Maintenance",
    "Pet Care",
    "Travel",
    "Travel Dining",
    "Travel Transport",
    "Travel Entertainment",
    "Travel Shopping",
    "Travel Lodging",
    "Travel Groceries",
    "Dining",
    "Transport",
    "Shopping",
    "Big Ticket Shopping",
    "Entertainment",
    "Subscriptions",
    "3P Payment",
    "General",
    "Credit Card",
    "Check",
    "HSA",
    "Income Tax",
    "Transfer",
    "CC Payment",
)

# Default Spend Bucket (Fixed / Discretionary / Maybe / Excluded) per category
CATEGORY_DEFAULT_BUCKET: dict[str, EligibilityStatus] = {
    # Fixed (Essential Floor)
    "groceries": EligibilityStatus.FIXED,
    "housing": EligibilityStatus.FIXED,
    "heloc": EligibilityStatus.FIXED,
    "property tax": EligibilityStatus.FIXED,
    "utilities + insurance": EligibilityStatus.FIXED,
    "utilities & insurance": EligibilityStatus.FIXED,
    "healthcare": EligibilityStatus.FIXED,
    "home maintenance": EligibilityStatus.FIXED,
    "home services": EligibilityStatus.FIXED,
    "car maintenance": EligibilityStatus.FIXED,
    "car registration": EligibilityStatus.FIXED,
    "car": EligibilityStatus.FIXED,
    "pet care": EligibilityStatus.FIXED,
    "gas / auto": EligibilityStatus.FIXED,
    "gas & auto": EligibilityStatus.FIXED,
    # Discretionary (Flexible)
    "home improvement": EligibilityStatus.DISCRETIONARY,
    "travel": EligibilityStatus.DISCRETIONARY,
    "travel dining": EligibilityStatus.DISCRETIONARY,
    "travel transport": EligibilityStatus.DISCRETIONARY,
    "travel entertainment": EligibilityStatus.DISCRETIONARY,
    "travel shopping": EligibilityStatus.DISCRETIONARY,
    "travel lodging": EligibilityStatus.DISCRETIONARY,
    "travel groceries": EligibilityStatus.DISCRETIONARY,
    "dining": EligibilityStatus.DISCRETIONARY,
    "transport": EligibilityStatus.DISCRETIONARY,
    "shopping": EligibilityStatus.DISCRETIONARY,
    "big ticket shopping": EligibilityStatus.DISCRETIONARY,
    "big-ticket shopping": EligibilityStatus.DISCRETIONARY,
    "entertainment": EligibilityStatus.DISCRETIONARY,
    "subscriptions": EligibilityStatus.DISCRETIONARY,
    "general": EligibilityStatus.DISCRETIONARY,
    # Maybe (Discretionary — third-party payments & checks)
    "3p payment": EligibilityStatus.MAYBE,
    "tp payment": EligibilityStatus.MAYBE,
    "check": EligibilityStatus.MAYBE,
    # Unreviewed until matched against imported card CSV (prevents double-counting)
    "credit card": EligibilityStatus.UNREVIEWED,
    # Excluded (transfers, HSA contributions, taxes, matched CC payments)
    "transfer": EligibilityStatus.EXCLUDED,
    "hsa": EligibilityStatus.EXCLUDED,
    "income tax": EligibilityStatus.EXCLUDED,
    "cc payment": EligibilityStatus.EXCLUDED,
}

STARTER_DEPOSIT_TYPES: tuple[str, ...] = (
    "Paycheck",
    "Interest",
    "Dividend",
    "Refund",
    "Rental Income",
    "HSA",
    "Transfer",
    "CC Payment",
    "Other",
)

# Fallback mapping from Chase / Capital One / Discover issuer categories to starter expense types
ISSUER_CATEGORY_MAP: dict[str, str] = {
    "groceries": "Groceries",
    "supermarkets": "Groceries",
    "food & drink": "Dining",
    "dining": "Dining",
    "restaurants": "Dining",
    "travel": "Travel",
    "travel/ entertainment": "Travel",
    "airfare": "Travel",
    "lodging": "Travel",
    "transit": "Transport",
    "transportation": "Transport",
    "parking": "Transport",
    "rideshare": "Transport",
    "gas": "Gas / Auto",
    "gasoline": "Gas / Auto",
    "gas/automotive": "Gas / Auto",
    "automotive": "Car Maintenance",
    "health & wellness": "Healthcare",
    "health care": "Healthcare",
    "medical services": "Healthcare",
    "shopping": "Shopping",
    "merchandise": "Shopping",
    "department stores": "Shopping",
    "bills & utilities": "Utilities + Insurance",
    "utilities": "Utilities + Insurance",
    "phone/cable": "Utilities + Insurance",
    "insurance": "Utilities + Insurance",
    "home": "Home Maintenance",
    "home improvement": "Home Improvement",
    "entertainment": "Entertainment",
    "subscriptions": "Subscriptions",
    "personal": "General",
    "professional services": "General",
    "services": "General",
    "other": "General",
    "other services": "General",
    "education": "General",
    "gifts & donations": "General",
}

ELIGIBILITY_ORDER: dict[EligibilityStatus, int] = {
    EligibilityStatus.FIXED: 0,
    EligibilityStatus.DISCRETIONARY: 1,
    EligibilityStatus.MAYBE: 2,
    EligibilityStatus.UNREVIEWED: 3,
    EligibilityStatus.EXCLUDED: 4,
}

DEFAULT_CATEGORY_PARENT_MAP: dict[str, str] = {
    # Housing (Fixed)
    "housing": "Housing",
    "mortgage": "Housing",
    "rent": "Housing",
    "heloc": "Housing",
    "property tax": "Housing",
    "property taxes": "Housing",
    "utilities + insurance": "Housing",
    "utilities & insurance": "Housing",
    "utilities and insurance": "Housing",
    "utilities": "Housing",
    "home insurance": "Housing",
    "homeowners insurance": "Housing",
    "hoa": "Housing",
    "home maintenance": "Housing",
    "home improvement": "Housing",
    # Car (Fixed)
    "gas / auto": "Car",
    "gas & auto": "Car",
    "gas and auto": "Car",
    "gas + auto": "Car",
    "gas": "Car",
    "auto": "Car",
    "car": "Car",
    "car registration": "Car",
    "vehicle registration": "Car",
    "dmv": "Car",
    "car maintenance": "Car",
    "auto maintenance": "Car",
    "car insurance": "Car",
    "auto insurance": "Car",
    "car payment": "Car",
    "auto loan": "Car",
    # Healthcare
    "healthcare": "Healthcare",
    "medical": "Healthcare",
    "dental": "Healthcare",
    "vision": "Healthcare",
    # Travel (Discretionary — flights, lodging & on-trip dining/transport/entertainment/shopping)
    "travel": "Travel",
    "travel dining": "Travel",
    "travel transport": "Travel",
    "travel entertainment": "Travel",
    "travel shopping": "Travel",
    "travel lodging": "Travel",
    "travel groceries": "Travel",
    "airfare": "Travel",
    "flights": "Travel",
    "lodging": "Travel",
    "hotels": "Travel",
    # Shopping (Discretionary — everyday shopping + big-ticket purchases)
    "shopping": "Shopping",
    "big ticket shopping": "Shopping",
    "big-ticket shopping": "Shopping",
    # Credit Card (groups Credit Card + Credit Card (<Issuer> #2) variants)
    "credit card": "Credit Card",
}

BUILTIN_PARENT_GROUPS: tuple[str, ...] = (
    "Housing",
    "Car",
    "Healthcare",
    "Travel",
    "Shopping",
    "Credit Card",
)

BUILTIN_CATEGORY_NAMES: tuple[str, ...] = tuple(
    dict.fromkeys([*STARTER_EXPENSE_TYPES, *BUILTIN_PARENT_GROUPS])
)

NESTED_SCOPE_SPECS: tuple[tuple[str, str, frozenset[EligibilityStatus]], ...] = (
    (
        "upper_bound",
        "Max Spend (Fixed + Flexible + Maybe)",
        frozenset(
            {EligibilityStatus.FIXED, EligibilityStatus.DISCRETIONARY, EligibilityStatus.MAYBE}
        ),
    ),
    (
        "confirmed",
        "Total Spend (Fixed + Flexible)",
        frozenset({EligibilityStatus.FIXED, EligibilityStatus.DISCRETIONARY}),
    ),
    ("fixed", "Fixed Only", frozenset({EligibilityStatus.FIXED})),
    ("discretionary", "Flexible Only", frozenset({EligibilityStatus.DISCRETIONARY})),
    (
        "all",
        "All (incl. Needs Review & Excluded)",
        frozenset(
            {
                EligibilityStatus.FIXED,
                EligibilityStatus.DISCRETIONARY,
                EligibilityStatus.MAYBE,
                EligibilityStatus.UNREVIEWED,
                EligibilityStatus.EXCLUDED,
            }
        ),
    ),
)

_NESTED_SCOPE_LOOKUP: dict[str, tuple[str, frozenset[EligibilityStatus]]] = {
    slug: (label, statuses) for slug, label, statuses in NESTED_SCOPE_SPECS
}

TYPE_SECTION_LABELS: dict[EligibilityStatus, str] = {
    EligibilityStatus.FIXED: "Fixed (Essential Floor)",
    EligibilityStatus.DISCRETIONARY: "Flexible",
    EligibilityStatus.MAYBE: "Maybe",
    EligibilityStatus.UNREVIEWED: "Needs Review",
    EligibilityStatus.EXCLUDED: "Excluded (Transfers / Tax / CC Payments)",
}


def normalize_category_key(raw: str) -> str:
    """Return a whitespace-normalized lowercase lookup key for an expense category."""
    return " ".join(raw.strip().lower().split())


def display_category(raw: str) -> str:
    """Return a non-empty display label for an expense category."""
    cleaned = raw.strip()
    return cleaned if cleaned else "(Uncategorized)"


def slugify_dom_id(prefix: str, text: str) -> str:
    """Return a safe HTML DOM id combining `prefix` and a slugified `text`."""
    slug = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return f"{prefix}-{slug or 'other'}"


def canonical_builtin_display_map() -> dict[str, str]:
    """Return `{normalized_key: canonical_display_name}` for all built-in categories."""
    return {normalize_category_key(name): name for name in BUILTIN_CATEGORY_NAMES}


def default_bucket_for_category(
    expense_type: str,
    bucket_overrides: dict[str, EligibilityStatus] | None = None,
) -> EligibilityStatus:
    """Return the natural SpendBucket for a category (defaults to Discretionary if unknown)."""
    cleaned = normalize_category_key(expense_type)
    if not cleaned:
        return EligibilityStatus.DISCRETIONARY
    if bucket_overrides is not None and cleaned in bucket_overrides:
        return bucket_overrides[cleaned]
    return CATEGORY_DEFAULT_BUCKET.get(cleaned, EligibilityStatus.DISCRETIONARY)


def map_issuer_category(issuer_category: str) -> str:
    """Map an issuer credit-card category string to a clean starter expense type (if known)."""
    cleaned = normalize_category_key(issuer_category)
    if not cleaned:
        return ""
    return ISSUER_CATEGORY_MAP.get(cleaned, "")


def resolve_nested_scope(raw_scope: str) -> tuple[str, str, frozenset[EligibilityStatus]]:
    """Validate and resolve a nested-report scope slug, defaulting to `'upper_bound'`."""
    cleaned = raw_scope.strip().lower()
    if cleaned in _NESTED_SCOPE_LOOKUP:
        label, statuses = _NESTED_SCOPE_LOOKUP[cleaned]
        return cleaned, label, statuses
    label, statuses = _NESTED_SCOPE_LOOKUP["upper_bound"]
    return "upper_bound", label, statuses


def default_parent_for_category(raw_expense_type: str) -> str:
    """Return built-in parent group name for `raw_expense_type`, or `''` if independent."""
    key = normalize_category_key(raw_expense_type)
    if not key:
        return ""
    if key in DEFAULT_CATEGORY_PARENT_MAP:
        return DEFAULT_CATEGORY_PARENT_MAP[key]
    if key.startswith("travel "):
        return "Travel"
    if key.startswith("credit card ("):
        return "Credit Card"
    return ""


def default_parent_key_for_category(raw_expense_type: str) -> str:
    """Return normalized built-in parent key for tree building (`''` for top-level roots)."""
    self_key = normalize_category_key(raw_expense_type)
    if not self_key:
        return ""
    parent_label = default_parent_for_category(raw_expense_type)
    parent_key = normalize_category_key(parent_label)
    if not parent_key or parent_key == self_key:
        return ""
    return parent_key


def resolve_parent_group(
    raw_expense_type: str,
    group_overrides: dict[str, str] | None = None,
) -> str:
    """Resolve the immediate display parent group name for a child `expense_type`.

    - Explicit user override `""` keeps the category independent (standalone).
    - Explicit non-empty override nests it under that parent group.
    - Otherwise falls back to `default_parent_for_category`, or standalone if none.
    """
    display = display_category(raw_expense_type)
    key = normalize_category_key(raw_expense_type)
    if not key:
        return display
    if group_overrides is not None and key in group_overrides:
        override_val = " ".join(group_overrides[key].strip().split())
        return override_val if override_val else display
    built_in = default_parent_for_category(raw_expense_type)
    return built_in if built_in else display
