"""Shared helpers for Spending Analyzer routes (category tree, filters, and date/amount parsers)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from centsibility.domain.expenses.categories import (
    CategoryTreeNode,
    build_category_tree,
    get_category_subtree_keys,
)
from centsibility.domain.expenses.taxonomy import normalize_category_key
from centsibility.money import quantize_cents
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import ExpenseCategoryConfig
from centsibility.web.forms import fstr, parse_dec


def resolve_custom_category(form: Any, field_name: str, custom_field_name: str) -> str:
    """Resolve a category `<select>` that supports `+ Custom category…` (`__custom__`)."""
    val = fstr(form, field_name)
    if val == "__custom__":
        return fstr(form, custom_field_name)
    return val


def load_category_tree(
    store: CentsibilityStore,
) -> tuple[
    tuple[CategoryTreeNode, ...],
    tuple[CategoryTreeNode, ...],
    dict[str, CategoryTreeNode],
    dict[str, ExpenseCategoryConfig],
]:
    observed = [*store.list_distinct_expense_types(), *store.list_rule_expense_types()]
    configs = store.list_expense_categories()
    roots, flat_nodes, by_key = build_category_tree(observed, category_configs=configs)
    return roots, flat_nodes, by_key, configs


def expense_type_options_from_tree(flat_nodes: tuple[CategoryTreeNode, ...]) -> list[str]:
    return sorted({n.name for n in flat_nodes}, key=str.lower)


def category_default_buckets_map(store: CentsibilityStore) -> dict[str, str]:
    return {k: v.value for k, v in store.get_category_default_buckets().items()}


def resolve_tx_category_filter(
    raw_expense_type: str,
    *,
    exact_only: bool,
    existing_types: list[str],
    by_key: dict[str, CategoryTreeNode],
) -> tuple[str | None, list[str] | None, list[str]]:
    """Resolve a Transactions Expense Type filter (supporting parent-category subtree matching).

    Returns `(single_expense_type, multi_expense_types, included_descendant_names)`.
    """
    cleaned = raw_expense_type.strip()
    if not cleaned:
        return None, None, []
    if cleaned == "__uncategorized__":
        return "__uncategorized__", None, []

    sel_key = normalize_category_key(cleaned)
    node = by_key.get(sel_key)
    if not exact_only and node is not None and node.descendant_keys:
        subtree_keys = get_category_subtree_keys(cleaned, by_key)
        matched_db = [t for t in existing_types if normalize_category_key(t) in subtree_keys]
        if cleaned not in matched_db:
            matched_db.append(cleaned)
        desc_names = sorted(
            (by_key[dk].name for dk in node.descendant_keys if dk in by_key),
            key=str.lower,
        )
        return None, matched_db, desc_names

    # Exact category match (case/whitespace-normalized across stored variants)
    matched_exact = [t for t in existing_types if normalize_category_key(t) == sel_key]
    if matched_exact:
        return None, matched_exact, []
    return cleaned, None, []


def parse_optional_iso_date(raw: str) -> date | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return date.fromisoformat(cleaned)
    except ValueError:
        return None


def parse_optional_amount_bound(raw: str, label: str) -> Decimal | None:
    cleaned = raw.strip()
    if not cleaned:
        return None
    return quantize_cents(parse_dec(cleaned, label))


def resolve_summary_year(years: list[int], raw_year: str) -> int:
    if raw_year.strip():
        try:
            return int(raw_year.strip())
        except ValueError:
            pass
    if years:
        return years[0]
    return date.today().year


def collect_flagged_double_count_ids(store: CentsibilityStore) -> tuple[dict[int, Any], set[str]]:
    """Load per-year double-count summaries and flatten all flagged transaction IDs."""
    dc_summaries = store.get_double_count_summaries()
    all_flagged_ids: set[str] = set()
    for summary in dc_summaries.values():
        all_flagged_ids.update(summary.flagged_tx_ids)
    return dc_summaries, all_flagged_ids
