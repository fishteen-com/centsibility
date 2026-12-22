"""Spending Analyzer routes: Transactions Grid, Inline/Bulk Tagging, Splits, CC & Quick-Triage."""

from __future__ import annotations

import math
import uuid
from datetime import date
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError

from centsibility.domain.expenses.cc_matching import (
    group_unmatched_cc_autopays_by_issuer,
    summarize_unmatched_cc_autopays,
)
from centsibility.domain.expenses.splits import SplitPartInput
from centsibility.domain.expenses.taxonomy import (
    STARTER_DEPOSIT_TYPES,
    default_bucket_for_category,
    normalize_category_key,
)
from centsibility.domain.expenses.triage import (
    group_unreviewed_withdrawals,
    normalize_merchant_pattern,
)
from centsibility.domain.expenses.trips import trip_comment_tag
from centsibility.money import ZERO, quantize_cents
from centsibility.storage.db import CentsibilityStore, resolve_tx_sort_clause
from centsibility.storage.models import (
    AccountKind,
    BankTransaction,
    CategorizationRule,
    DepositEligibility,
    EligibilityStatus,
    RuleDirection,
    RuleMatchMode,
)
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.expenses._common import (
    category_default_buckets_map,
    collect_flagged_double_count_ids,
    expense_type_options_from_tree,
    load_category_tree,
    parse_optional_amount_bound,
    parse_optional_iso_date,
    resolve_custom_category,
    resolve_tx_category_filter,
)
from centsibility.web.forms import (
    fbool,
    format_validation_error,
    fstr,
    parse_date,
    parse_dec,
    parse_int,
    set_flash,
    wants_json_response,
)
from centsibility.web.templating import templates

router = APIRouter()

_ALLOWED_TX_FILTER_KEYS: tuple[str, ...] = (
    "year",
    "bank",
    "account_kind",
    "expense_type",
    "exact_cat",
    "eligible",
    "direction",
    "date_from",
    "date_to",
    "trip",
    "q",
    "sort",
    "dir",
    "page",
    "per_page",
    "triage",
    "cc_open",
)


def _clean_transactions_qs(return_qs: str, *, extra: dict[str, str] | None = None) -> str:
    """Re-encode only whitelisted filter query params so open redirects are impossible."""
    parsed = parse_qs(return_qs.lstrip("?"), keep_blank_values=False)
    clean: dict[str, str] = {}
    for key in _ALLOWED_TX_FILTER_KEYS:
        vals = parsed.get(key)
        if vals and vals[0].strip():
            clean[key] = vals[0].strip()
    if extra:
        clean.update(extra)
    return urlencode(clean)


def _serialize_tx_patch(tx: BankTransaction) -> dict[str, Any]:
    return {
        "id": tx.id,
        "expense_type": tx.expense_type,
        "eligible_expense": tx.eligible_expense.value,
        "deposit_type": tx.deposit_type,
        "eligible_deposit": tx.eligible_deposit.value,
        "is_refund_offset": tx.is_refund_offset,
        "comments": tx.comments,
    }


def _compute_live_unreviewed_counts(
    store: CentsibilityStore, return_qs: str
) -> dict[str, int]:
    """Recompute the filtered and all-years unreviewed withdrawal counts for live KPI updates."""
    parsed = parse_qs(return_qs.lstrip("?"), keep_blank_values=False)

    def _first(key: str) -> str:
        vals = parsed.get(key)
        return vals[0].strip() if vals and vals[0].strip() else ""

    year_raw = _first("year")
    tax_year_int: int | None = None
    if year_raw and year_raw != "all":
        try:
            tax_year_int = int(year_raw)
        except ValueError:
            tax_year_int = None

    acct_kind_raw = _first("account_kind")
    acct_kind_enum: AccountKind | None = None
    if acct_kind_raw:
        try:
            acct_kind_enum = AccountKind(acct_kind_raw)
        except ValueError:
            acct_kind_enum = None

    _, all_flagged_ids = collect_flagged_double_count_ids(store)

    trip_id_raw = _first("trip")
    trip_obj = store.get_travel_trip(trip_id_raw) if trip_id_raw else None
    trip_tag_val = trip_comment_tag(trip_obj.name) if trip_obj is not None else None

    existing_types = store.list_distinct_expense_types()
    _, _, by_key, _ = load_category_tree(store)
    exp_single, exp_multi, _ = resolve_tx_category_filter(
        _first("expense_type"),
        exact_only=_first("exact_cat") == "1",
        existing_types=existing_types,
        by_key=by_key,
    )

    _, _, _, _, unreviewed_count = store.query_bank_transactions(
        tax_year=tax_year_int,
        source_bank=_first("bank") or None,
        account_kind=acct_kind_enum,
        expense_type=exp_single,
        expense_types=exp_multi,
        eligible_filter=_first("eligible") or None,
        direction=_first("direction") or None,
        date_from=parse_optional_iso_date(_first("date_from")),
        date_to=parse_optional_iso_date(_first("date_to")),
        trip_tag=trip_tag_val,
        search=_first("q") or None,
        flagged_tx_ids=all_flagged_ids,
        limit=1,
        offset=0,
    )
    unreviewed_by_year = store.count_unreviewed_withdrawals_by_year()
    total_all = sum(cnt for _, cnt in unreviewed_by_year)
    return {
        "unreviewed_count": unreviewed_count,
        "total_unreviewed_all_years": total_all,
    }


def _build_single_tx_suggestion(
    store: CentsibilityStore,
    saved_tx: BankTransaction,
    *,
    exp_type: str,
    elig_exp: EligibilityStatus,
    dep_type: str,
    elig_dep: DepositEligibility,
) -> dict[str, Any] | None:
    pattern = normalize_merchant_pattern(saved_tx.description)
    is_wdr = saved_tx.withdrawals_usd > ZERO
    has_tag = bool(
        (is_wdr and (exp_type or elig_exp is not EligibilityStatus.UNREVIEWED))
        or (not is_wdr and (dep_type or elig_dep is not DepositEligibility.NONE))
    )
    if not has_tag or len(pattern) < 3:
        return None

    sim = store.find_similar_transactions(
        pattern=pattern,
        is_withdrawal=is_wdr,
        exclude_tx_ids={saved_tx.id},
        source_bank=None,
        account_kind=None,
        target_expense_type=exp_type,
        target_eligible_expense=elig_exp if is_wdr else None,
        target_deposit_type=dep_type,
        target_eligible_deposit=elig_dep if not is_wdr else None,
        sample_limit=6,
    )
    if sim["total_count"] <= 0:
        return None

    return {
        "tx_id": saved_tx.id,
        "pattern": pattern,
        "name": pattern[:40],
        "source_bank": saved_tx.source_bank,
        "account_kind": saved_tx.account_kind.value,
        "direction": "withdrawal" if is_wdr else "deposit",
        "expense_type": exp_type,
        "eligible_expense": elig_exp.value if is_wdr else "",
        "deposit_type": dep_type,
        "eligible_deposit": elig_dep.value if not is_wdr else "",
        "matching_count": int(sim["total_count"]),
        "matching_total_usd": str(sim["total_usd"]),
        "non_manual_count": int(sim["non_manual_count"]),
        "manual_count": int(sim["manual_count"]),
        "samples": sim["samples"],
        "existing_rule_id": sim["existing_rule_id"],
        "existing_rule_name": sim["existing_rule_name"],
    }


def _build_bulk_suggestions(
    store: CentsibilityStore,
    updated_txs: list[BankTransaction],
    *,
    expense_type: str,
    eligible_expense: EligibilityStatus | None,
) -> list[dict[str, Any]]:
    """Build similar-row suggestions from bulk-updated rows (even when no rule exists)."""
    if not updated_txs:
        return []
    excluded_ids = {t.id for t in updated_txs}
    seen_keys: set[tuple[str, bool]] = set()
    suggestions: list[dict[str, Any]] = []
    bucket_overrides = store.get_category_default_buckets()

    for tx in updated_txs:
        is_wdr = tx.withdrawals_usd > ZERO
        if not is_wdr:
            continue
        pattern = normalize_merchant_pattern(tx.description)
        if len(pattern) < 3:
            continue
        key = (pattern.lower(), is_wdr)
        if key in seen_keys:
            continue
        seen_keys.add(key)

        effective_exp = expense_type or tx.expense_type
        effective_elig = eligible_expense
        if effective_elig is None and expense_type:
            default_elig = default_bucket_for_category(
                expense_type, bucket_overrides=bucket_overrides
            )
            if default_elig is not EligibilityStatus.UNREVIEWED:
                effective_elig = default_elig

        sim = store.find_similar_transactions(
            pattern=pattern,
            is_withdrawal=True,
            exclude_tx_ids=excluded_ids,
            source_bank=None,
            account_kind=None,
            target_expense_type=effective_exp,
            target_eligible_expense=effective_elig,
            sample_limit=5,
        )
        if sim["total_count"] <= 0:
            continue
        suggestions.append(
            {
                "pattern": pattern,
                "name": pattern[:40],
                "source_bank": tx.source_bank,
                "account_kind": tx.account_kind.value,
                "direction": "withdrawal",
                "expense_type": expense_type,
                "eligible_expense": effective_elig.value if effective_elig else "",
                "deposit_type": "",
                "eligible_deposit": "",
                "matching_count": int(sim["total_count"]),
                "matching_total_usd": str(sim["total_usd"]),
                "non_manual_count": int(sim["non_manual_count"]),
                "manual_count": int(sim["manual_count"]),
                "samples": sim["samples"],
                "existing_rule_id": sim["existing_rule_id"],
                "existing_rule_name": sim["existing_rule_name"],
            }
        )
        if len(suggestions) >= 8:
            break

    suggestions.sort(key=lambda item: (-int(item["matching_count"]), str(item["pattern"])))
    return suggestions


def _safe_transactions_redirect(
    return_qs: str,
    *,
    extra: dict[str, str] | None = None,
    anchor: str = "",
) -> RedirectResponse:
    qs = _clean_transactions_qs(return_qs, extra=extra)
    target = f"/expenses/transactions?{qs}" if qs else "/expenses/transactions"
    if anchor:
        target = f"{target}#{anchor.lstrip('#')}"
    return RedirectResponse(target, status_code=303)


@router.get("/transactions", response_class=HTMLResponse)
def expenses_transactions_view(
    request: Request,
    store: StoreDep,
    year: str = "",
    bank: str = "",
    account_kind: str = "",
    expense_type: str = "",
    exact_cat: str = "",
    eligible: str = "",
    direction: str = "",
    date_from: str = "",
    date_to: str = "",
    min_amt: str = "",
    max_amt: str = "",
    trip: str = "",
    tag: str = "",
    q: str = "",
    sort: str = "",
    dir: str = "",
    page: int = 1,
    per_page: int = 100,
    split_tx: str = "",
    rule_from_tx: str = "",
    triage: str = "",
) -> Response:
    years = store.list_bank_transaction_years()
    banks = store.list_distinct_source_banks()
    existing_types = store.list_distinct_expense_types()
    _, flat_cat_nodes, cat_by_key, _ = load_category_tree(store)
    expense_type_options = expense_type_options_from_tree(flat_cat_nodes)
    saved_trips = store.list_travel_trips()
    all_tags = store.list_distinct_tags()
    selected_tag = tag.strip().lstrip("#").lower()

    trip_id_clean = trip.strip()
    active_trip = next((t for t in saved_trips if t.id == trip_id_clean), None)
    selected_trip_str = active_trip.id if active_trip is not None else ""
    active_trip_tag = trip_comment_tag(active_trip.name) if active_trip is not None else None

    parsed_date_from = parse_optional_iso_date(date_from)
    parsed_date_to = parse_optional_iso_date(date_to)
    date_from_str = parsed_date_from.isoformat() if parsed_date_from is not None else ""
    date_to_str = parsed_date_to.isoformat() if parsed_date_to is not None else ""

    parsed_min_amt: Decimal | None = None
    parsed_max_amt: Decimal | None = None
    try:
        parsed_min_amt = parse_optional_amount_bound(min_amt, "Min Amount")
    except ValueError:
        parsed_min_amt = None
    try:
        parsed_max_amt = parse_optional_amount_bound(max_amt, "Max Amount")
    except ValueError:
        parsed_max_amt = None
    min_amt_str = str(parsed_min_amt) if parsed_min_amt is not None else ""
    max_amt_str = str(parsed_max_amt) if parsed_max_amt is not None else ""

    # Default to most recent year unless 'all', date-filtered, or trip-filtered
    selected_year_str = year.strip()
    tax_year_int: int | None = None
    if selected_year_str == "all":
        tax_year_int = None
    elif selected_year_str:
        try:
            tax_year_int = int(selected_year_str)
        except ValueError:
            tax_year_int = years[0] if years else None
            selected_year_str = str(tax_year_int) if tax_year_int is not None else "all"
    elif (
        parsed_date_from is not None
        or parsed_date_to is not None
        or active_trip is not None
    ):
        tax_year_int = None
        selected_year_str = "all"
    elif years:
        tax_year_int = years[0]
        selected_year_str = str(tax_year_int)
    else:
        selected_year_str = "all"

    acct_kind_enum: AccountKind | None = None
    if account_kind.strip():
        try:
            acct_kind_enum = AccountKind(account_kind.strip())
        except ValueError:
            acct_kind_enum = None

    exact_cat_only = exact_cat.strip() in {"1", "true", "yes", "on"}
    exp_single, exp_multi, included_subcats = resolve_tx_category_filter(
        expense_type,
        exact_only=exact_cat_only,
        existing_types=existing_types,
        by_key=cat_by_key,
    )
    selected_cat_node = (
        cat_by_key.get(normalize_category_key(expense_type))
        if expense_type.strip() and expense_type.strip() != "__uncategorized__"
        else None
    )
    selected_cat_has_children = bool(selected_cat_node and selected_cat_node.descendant_keys)

    raw_sort = sort.strip().lower() or "date"
    default_dir_for_col = "desc" if raw_sort in {"date", "amount"} else "asc"
    active_sort, active_dir, _ = resolve_tx_sort_clause(
        raw_sort, dir.strip().lower() or default_dir_for_col
    )

    dc_summaries, all_flagged_ids = collect_flagged_double_count_ids(store)

    safe_per_page = per_page if per_page in {50, 100, 250, 500} else 100
    safe_page = max(1, page)
    offset = (safe_page - 1) * safe_per_page

    rows, total_count, sum_wdr, sum_dep, unreviewed_count = store.query_bank_transactions(
        tax_year=tax_year_int,
        source_bank=bank.strip() or None,
        account_kind=acct_kind_enum,
        expense_type=exp_single,
        expense_types=exp_multi,
        eligible_filter=eligible.strip() or None,
        direction=direction.strip() or None,
        date_from=parsed_date_from,
        date_to=parsed_date_to,
        min_amount_usd=parsed_min_amt,
        max_amount_usd=parsed_max_amt,
        trip_tag=active_trip_tag,
        tag=selected_tag or None,
        search=q.strip() or None,
        flagged_tx_ids=all_flagged_ids,
        sort_by=active_sort,
        sort_dir=active_dir,
        limit=safe_per_page,
        offset=offset,
    )

    total_pages = max(1, math.ceil(total_count / safe_per_page))
    if safe_page > total_pages and total_count > 0:
        safe_page = total_pages
        offset = (safe_page - 1) * safe_per_page
        rows, total_count, sum_wdr, sum_dep, unreviewed_count = store.query_bank_transactions(
            tax_year=tax_year_int,
            source_bank=bank.strip() or None,
            account_kind=acct_kind_enum,
            expense_type=exp_single,
            expense_types=exp_multi,
            eligible_filter=eligible.strip() or None,
            direction=direction.strip() or None,
            date_from=parsed_date_from,
            date_to=parsed_date_to,
            trip_tag=active_trip_tag,
            search=q.strip() or None,
            flagged_tx_ids=all_flagged_ids,
            sort_by=active_sort,
            sort_dir=active_dir,
            limit=safe_per_page,
            offset=offset,
        )

    active_params: dict[str, str] = {"year": selected_year_str}
    if bank.strip():
        active_params["bank"] = bank.strip()
    if acct_kind_enum is not None:
        active_params["account_kind"] = acct_kind_enum.value
    if expense_type.strip():
        active_params["expense_type"] = expense_type.strip()
        if exact_cat_only:
            active_params["exact_cat"] = "1"
    if eligible.strip():
        active_params["eligible"] = eligible.strip()
    if direction.strip():
        active_params["direction"] = direction.strip()
    if date_from_str:
        active_params["date_from"] = date_from_str
    if date_to_str:
        active_params["date_to"] = date_to_str
    if min_amt_str:
        active_params["min_amt"] = min_amt_str
    if max_amt_str:
        active_params["max_amt"] = max_amt_str
    if selected_trip_str:
        active_params["trip"] = selected_trip_str
    if selected_tag:
        active_params["tag"] = selected_tag
    if q.strip():
        active_params["q"] = q.strip()
    if active_sort != "date" or active_dir != "desc":
        active_params["sort"] = active_sort
        active_params["dir"] = active_dir
    if safe_per_page != 100:
        active_params["per_page"] = str(safe_per_page)
    if safe_page > 1:
        active_params["page"] = str(safe_page)
    return_qs = urlencode(active_params)

    def _page_qs(target_page: int) -> str:
        p = dict(active_params)
        p["page"] = str(target_page)
        return urlencode(p)

    # Server-side sort links across ALL matching pages (resets to page 1)
    base_sort_params = {k: v for k, v in active_params.items() if k not in {"page", "sort", "dir"}}
    sort_links: dict[str, dict[str, Any]] = {}
    for col, default_col_dir in (
        ("date", "desc"),
        ("account", "asc"),
        ("description", "asc"),
        ("amount", "desc"),
        ("expense_type", "asc"),
        ("eligible", "asc"),
        ("comments", "asc"),
    ):
        is_act = active_sort == col
        next_dir = ("desc" if active_dir == "asc" else "asc") if is_act else default_col_dir
        p = dict(base_sort_params)
        p["sort"] = col
        p["dir"] = next_dir
        sort_links[col] = {
            "href": f"/expenses/transactions?{urlencode(p)}",
            "aria_sort": (
                ("ascending" if active_dir == "asc" else "descending") if is_act else ""
            ),
            "is_active": is_act,
        }

    exact_toggle_params = {k: v for k, v in active_params.items() if k not in {"page", "exact_cat"}}
    if not exact_cat_only:
        exact_toggle_params["exact_cat"] = "1"
    exact_toggle_qs = urlencode(exact_toggle_params)

    active_dc_summaries = (
        [dc_summaries[tax_year_int]]
        if (tax_year_int is not None and tax_year_int in dc_summaries)
        else list(dc_summaries.values())
    )

    split_target = store.get_bank_transaction(split_tx.strip()) if split_tx.strip() else None
    if split_target is not None and (
        split_target.is_split_parent or split_target.parent_tx_id is not None
    ):
        split_target = None

    rule_source_tx = (
        store.get_bank_transaction(rule_from_tx.strip()) if rule_from_tx.strip() else None
    )

    unreviewed_scope_txs = store.list_bank_transactions(
        tax_year=tax_year_int,
        source_bank=bank.strip() or None,
        account_kind=acct_kind_enum,
        eligible_expense=EligibilityStatus.UNREVIEWED,
        include_split_parents=False,
    )
    unreviewed_groups = group_unreviewed_withdrawals(unreviewed_scope_txs, limit=12)
    unmatched_cc_count, unmatched_cc_total_usd = summarize_unmatched_cc_autopays(
        unreviewed_scope_txs
    )
    imported_card_issuers = store.list_imported_credit_card_issuers(tax_year=tax_year_int)
    all_card_txs = store.list_bank_transactions(
        account_kind=AccountKind.CREDIT_CARD,
        include_split_parents=False,
    )
    if tax_year_int is not None:
        win_lo = date(tax_year_int - 1, 10, 15)
        win_hi = date(tax_year_int + 1, 1, 15)
        card_txs_in_scope = [t for t in all_card_txs if win_lo <= t.tx_date <= win_hi]
    else:
        card_txs_in_scope = all_card_txs
    unmatched_cc_groups = group_unmatched_cc_autopays_by_issuer(
        unreviewed_scope_txs,
        imported_card_issuers=imported_card_issuers,
        card_txs_in_scope=card_txs_in_scope,
    )

    unreviewed_by_year = store.count_unreviewed_withdrawals_by_year()
    total_unreviewed_all_years = sum(cnt for _, cnt in unreviewed_by_year)
    other_years_unreviewed = [
        (yr, cnt) for yr, cnt in unreviewed_by_year if tax_year_int is None or yr != tax_year_int
    ]

    raw_suggestion = request.session.pop("rule_suggestion", None)
    rule_suggestion = raw_suggestion if isinstance(raw_suggestion, dict) else None
    return templates.TemplateResponse(
        request,
        "expenses_transactions.html",
        {
            "rule_suggestion": rule_suggestion,
            "rows": rows,
            "total_count": total_count,
            "sum_withdrawals_usd": sum_wdr,
            "sum_deposits_usd": sum_dep,
            "unreviewed_count": unreviewed_count,
            "unreviewed_by_year": unreviewed_by_year,
            "other_years_unreviewed": other_years_unreviewed,
            "total_unreviewed_all_years": total_unreviewed_all_years,
            "unreviewed_groups": unreviewed_groups,
            "keep_triage_open": triage.strip() == "1" or eligible.strip() == "Unreviewed",
            "unmatched_cc_count": unmatched_cc_count,
            "unmatched_cc_total_usd": unmatched_cc_total_usd,
            "unmatched_cc_groups": unmatched_cc_groups,
            "tax_year_int": tax_year_int,
            "years": years,
            "banks": banks,
            "expense_type_options": expense_type_options,
            "category_tree_nodes": flat_cat_nodes,
            "category_default_buckets": category_default_buckets_map(store),
            "deposit_type_options": STARTER_DEPOSIT_TYPES,
            "selected_year": selected_year_str,
            "selected_bank": bank.strip(),
            "selected_account_kind": acct_kind_enum.value if acct_kind_enum else "",
            "selected_expense_type": expense_type.strip(),
            "selected_cat_has_children": selected_cat_has_children,
            "included_subcategories": included_subcats,
            "exact_cat_only": exact_cat_only,
            "exact_toggle_qs": exact_toggle_qs,
            "selected_eligible": eligible.strip(),
            "selected_direction": direction.strip(),
            "date_from": date_from_str,
            "date_to": date_to_str,
            "min_amt": min_amt_str,
            "max_amt": max_amt_str,
            "saved_trips": saved_trips,
            "selected_trip": selected_trip_str,
            "active_trip": active_trip,
            "all_tags": all_tags,
            "selected_tag": selected_tag,
            "search_q": q.strip(),
            "active_sort": active_sort,
            "active_dir": active_dir,
            "sort_links": sort_links,
            "page": safe_page,
            "per_page": safe_per_page,
            "total_pages": total_pages,
            "prev_qs": _page_qs(safe_page - 1) if safe_page > 1 else "",
            "next_qs": _page_qs(safe_page + 1) if safe_page < total_pages else "",
            "return_qs": return_qs,
            "flagged_tx_ids": all_flagged_ids,
            "active_dc_summaries": active_dc_summaries,
            "split_target": split_target,
            "rule_source_tx": rule_source_tx,
            "account_kinds": list(AccountKind),
            "eligibility_options": list(EligibilityStatus),
            "rule_eligibility_options": [
                EligibilityStatus.FIXED,
                EligibilityStatus.DISCRETIONARY,
                EligibilityStatus.MAYBE,
                EligibilityStatus.EXCLUDED,
            ],
            "deposit_eligibility_options": list(DepositEligibility),
        },
    )


@router.post("/transactions/{tx_id}/update")
async def expenses_transaction_update(
    request: Request, tx_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")
    wants_json = wants_json_response(request)

    try:
        elig_exp = EligibilityStatus(
            fstr(form, "eligible_expense", EligibilityStatus.UNREVIEWED.value)
        )
        elig_dep = DepositEligibility(
            fstr(form, "eligible_deposit", DepositEligibility.NONE.value)
        )
        exp_type = resolve_custom_category(form, "expense_type", "expense_type_custom")
        dep_type = fstr(form, "deposit_type")
        updated = store.update_bank_transaction_tags(
            tx_id,
            expense_type=exp_type,
            eligible_expense=elig_exp,
            deposit_type=dep_type,
            eligible_deposit=elig_dep,
            is_refund_offset=fbool(form, "is_refund_offset"),
            comments=fstr(form, "comments"),
            display_merchant=fstr(form, "display_merchant") if "display_merchant" in form else None,
            tags=fstr(form, "tags") if "tags" in form else None,
        )
        if updated:
            saved_tx = store.get_bank_transaction(tx_id)
            suggestion = (
                _build_single_tx_suggestion(
                    store,
                    saved_tx,
                    exp_type=exp_type,
                    elig_exp=elig_exp,
                    dep_type=dep_type,
                    elig_dep=elig_dep,
                )
                if saved_tx is not None
                else None
            )
            if wants_json:
                counts = _compute_live_unreviewed_counts(store, return_qs)
                return JSONResponse(
                    {
                        "ok": True,
                        "message": "Saved",
                        "tx": _serialize_tx_patch(saved_tx) if saved_tx is not None else None,
                        "suggestion": suggestion,
                        **counts,
                    }
                )
            set_flash(request, ok="Saved transaction tags.")
            if suggestion is not None:
                request.session["rule_suggestion"] = suggestion
        else:
            if wants_json:
                return JSONResponse(
                    {"ok": False, "error": "Transaction not found."}, status_code=404
                )
            set_flash(request, err="Transaction not found.")
    except ValueError as exc:
        if wants_json:
            return JSONResponse(
                {"ok": False, "error": f"Invalid transaction tag value: {exc}"},
                status_code=400,
            )
        set_flash(request, err=f"Invalid transaction tag value: {exc}")
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/bulk")
async def expenses_transactions_bulk(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")
    wants_json = wants_json_response(request)

    tx_ids = [str(v).strip() for v in form.getlist("tx_ids") if str(v).strip()]
    action = fstr(form, "bulk_action", "tag")
    if not tx_ids:
        err_msg = "Select at least one transaction row first."
        if wants_json:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        set_flash(request, err=err_msg)
        return _safe_transactions_redirect(return_qs)

    if action == "delete":
        deleted, skipped_children = store.delete_bank_transactions(tx_ids)
        msg = f"Deleted {deleted} transaction(s)."
        if skipped_children > 0:
            msg += (
                f" Skipped {skipped_children} split child row(s) — "
                "use Unsplit on a split transaction before deleting."
            )
        if wants_json:
            remaining = {t.id for t in store.get_bank_transactions_by_ids(tx_ids)}
            deleted_ids = [tid for tid in tx_ids if tid not in remaining]
            counts = _compute_live_unreviewed_counts(store, return_qs)
            return JSONResponse(
                {
                    "ok": True,
                    "action": "delete",
                    "message": msg,
                    "deleted_ids": deleted_ids,
                    **counts,
                }
            )
        set_flash(request, ok=msg)
        return _safe_transactions_redirect(return_qs)

    if action in ("mark_refund", "clear_refund"):
        is_mark = action == "mark_refund"
        cnt = store.bulk_update_bank_transactions(tx_ids, is_refund_offset=is_mark)
        msg = (
            f"Marked {cnt} row(s) as Refund Offset."
            if is_mark
            else f"Cleared Refund Offset on {cnt} row(s)."
        )
        if wants_json:
            updated_txs = store.get_bank_transactions_by_ids(tx_ids)
            counts = _compute_live_unreviewed_counts(store, return_qs)
            return JSONResponse(
                {
                    "ok": True,
                    "action": action,
                    "message": msg,
                    "updated_count": cnt,
                    "updated_rows": [_serialize_tx_patch(t) for t in updated_txs],
                    "suggestions": [],
                    **counts,
                }
            )
        set_flash(request, ok=msg)
        return _safe_transactions_redirect(return_qs)

    bulk_exp_type = resolve_custom_category(
        form, "bulk_expense_type", "bulk_expense_type_custom"
    )
    bulk_elig_raw = fstr(form, "bulk_eligible_expense")
    if not bulk_exp_type and not bulk_elig_raw:
        err_msg = "Choose an Expense Type and/or Eligible status to apply to selected rows."
        if wants_json:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        set_flash(request, err=err_msg)
        return _safe_transactions_redirect(return_qs)

    try:
        elig_enum = EligibilityStatus(bulk_elig_raw) if bulk_elig_raw else None
    except ValueError as exc:
        err_msg = f"Invalid eligibility value: {exc}"
        if wants_json:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        set_flash(request, err=err_msg)
        return _safe_transactions_redirect(return_qs)

    cnt = store.bulk_update_bank_transactions(
        tx_ids,
        expense_type=bulk_exp_type if bulk_exp_type else None,
        eligible_expense=elig_enum,
        auto_fill_unreviewed_bucket=True,
    )
    updated_txs = store.get_bank_transactions_by_ids(tx_ids)
    suggestions = _build_bulk_suggestions(
        store,
        updated_txs,
        expense_type=bulk_exp_type,
        eligible_expense=elig_enum,
    )
    msg = f"Updated {cnt} selected transaction(s)."
    if wants_json:
        counts = _compute_live_unreviewed_counts(store, return_qs)
        return JSONResponse(
            {
                "ok": True,
                "action": "tag",
                "message": msg,
                "updated_count": cnt,
                "updated_rows": [_serialize_tx_patch(t) for t in updated_txs],
                "suggestions": suggestions,
                **counts,
            }
        )
    set_flash(request, ok=msg)
    if suggestions:
        request.session["rule_suggestion"] = suggestions[0]
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/manual")
async def expenses_transaction_add_manual(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")

    try:
        tx_date = parse_date(fstr(form, "tx_date"), "Date")
        assert tx_date is not None
        desc = fstr(form, "description")
        if not desc:
            raise ValueError("Description is required.")
        wdr = quantize_cents(
            parse_dec(fstr(form, "withdrawals_usd"), "Withdrawals", default=ZERO)
        )
        dep = quantize_cents(parse_dec(fstr(form, "deposits_usd"), "Deposits", default=ZERO))
        if wdr < ZERO or dep < ZERO:
            raise ValueError("Amounts must be non-negative.")
        if wdr == ZERO and dep == ZERO:
            raise ValueError("Enter a Withdrawal or Deposit amount greater than $0.00.")
        acct_kind = AccountKind(fstr(form, "account_kind", AccountKind.BANK.value))
        elig_exp = EligibilityStatus(
            fstr(form, "eligible_expense", EligibilityStatus.DISCRETIONARY.value)
        )
        tx = BankTransaction(
            id=uuid.uuid4().hex,
            tax_year=tx_date.year,
            source_bank=fstr(form, "source_bank", "manual").lower() or "manual",
            account_name=fstr(form, "account_name", "Cash / Manual") or "Cash / Manual",
            account_kind=acct_kind,
            tx_date=tx_date,
            description=desc,
            deposits_usd=dep,
            deposit_type=fstr(form, "deposit_type"),
            eligible_deposit=(
                DepositEligibility.YES if dep > ZERO else DepositEligibility.NONE
            ),
            withdrawals_usd=wdr,
            expense_type=fstr(form, "expense_type"),
            eligible_expense=elig_exp,
            is_refund_offset=fbool(form, "is_refund_offset") if dep > ZERO else False,
            comments=fstr(form, "comments"),
            import_fingerprint=None,
            is_manual_override=True,
        )
        store.insert_bank_transactions([tx])
        set_flash(request, ok=f"Added manual transaction '{tx.description}'.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Manual transaction error: {exc}")
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/{tx_id}/split")
async def expenses_transaction_split(
    request: Request, tx_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")

    amounts_raw = [str(v).strip() for v in form.getlist("part_amount_usd")]
    types_raw = [str(v).strip() for v in form.getlist("part_expense_type")]
    eligs_raw = [str(v).strip() for v in form.getlist("part_eligible_expense")]
    comments_raw = [str(v).strip() for v in form.getlist("part_comments")]

    parts: list[SplitPartInput] = []
    try:
        for idx, raw_amt in enumerate(amounts_raw):
            if not raw_amt:
                continue
            amt = parse_dec(raw_amt, f"Split part #{idx + 1} amount")
            exp_type = types_raw[idx] if idx < len(types_raw) else ""
            elig_str = (
                eligs_raw[idx] if idx < len(eligs_raw) else EligibilityStatus.DISCRETIONARY.value
            )
            note = comments_raw[idx] if idx < len(comments_raw) else ""
            parts.append(
                SplitPartInput(
                    amount_usd=amt,
                    expense_type=exp_type,
                    eligible_expense=EligibilityStatus(elig_str),
                    comments=note,
                )
            )
        children = store.split_bank_transaction(tx_id, parts)
        set_flash(request, ok=f"Split transaction into {len(children)} exact-sum rows.")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Split error: {exc}")
        return _safe_transactions_redirect(return_qs, extra={"split_tx": tx_id})
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/{parent_id}/unsplit")
async def expenses_transaction_unsplit(
    request: Request, parent_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")
    if store.unsplit_bank_transaction(parent_id):
        set_flash(request, ok="Unsplit transaction and restored original row.")
    else:
        set_flash(request, err="Original split parent not found.")
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/match-cc")
async def expenses_transactions_match_cc(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")
    exact_cnt, flagged_cnt = store.auto_match_cc_payments()
    if exact_cnt > 0:
        msg = (
            f"Auto-matched {exact_cnt} checking CC payment(s) by exact amount (±5 days) "
            "and marked them CC Payment / Excluded."
        )
        if flagged_cnt > 0:
            msg += f" {flagged_cnt} same-issuer payment(s) remain flagged for review."
        set_flash(request, ok=msg)
    else:
        set_flash(
            request,
            ok="No additional checking CC payments exact-matched imported credit-card CSVs.",
        )
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/cc/track-checking")
async def expenses_transactions_track_cc_via_checking(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")

    issuer_key = fstr(form, "issuer_key")
    bucket_raw = fstr(form, "spend_bucket", EligibilityStatus.DISCRETIONARY.value)
    raw_year = fstr(form, "tax_year")
    tax_year: int | None = None
    if raw_year and raw_year != "all":
        try:
            tax_year = int(raw_year)
        except ValueError:
            tax_year = None

    try:
        bucket = EligibilityStatus(bucket_raw)
        if bucket not in {
            EligibilityStatus.FIXED,
            EligibilityStatus.DISCRETIONARY,
            EligibilityStatus.MAYBE,
        }:
            raise ValueError("Choose Fixed, Discretionary, or Maybe.")
        if not issuer_key:
            raise ValueError("Missing card issuer.")
        tx_cnt, rule_cnt = store.track_cc_issuer_via_checking(
            issuer_key,
            spend_bucket=bucket,
            tax_year=tax_year,
        )
        msg = f"Tracked {tx_cnt} checking CC payment(s) as {bucket.value}."
        if rule_cnt > 0:
            msg += (
                f" Updated {rule_cnt} auto-rule(s) so future checking imports "
                "count this card automatically."
            )
        set_flash(request, ok=msg)
    except ValueError as exc:
        set_flash(request, err=f"Card tracking error: {exc}")
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/cc/exclude-issuer")
async def expenses_transactions_exclude_cc_issuer(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")

    issuer_key = fstr(form, "issuer_key")
    raw_year = fstr(form, "tax_year")
    tax_year: int | None = None
    if raw_year and raw_year != "all":
        try:
            tax_year = int(raw_year)
        except ValueError:
            tax_year = None

    if not issuer_key:
        set_flash(request, err="Missing card issuer.")
        return _safe_transactions_redirect(return_qs)

    excluded = store.exclude_cc_issuer_checking_payments(issuer_key, tax_year=tax_year)
    set_flash(
        request,
        ok=(
            f"Excluded {excluded} checking payment(s) as CC Payment transfers "
            "(spending is itemized in the card CSV)."
        ),
    )
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/cc/apply-decisions")
async def expenses_transactions_cc_apply_decisions(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    """Apply per-row checking CC payment decisions (Exclude as Transfer or Count as Spending)."""
    return_qs = fstr(form, "return_qs")

    tx_ids = [str(v).strip() for v in form.getlist("cc_tx_id")]
    actions = [str(v).strip().lower() for v in form.getlist("cc_action")]
    labels = [str(v).strip() for v in form.getlist("cc_label")]

    decisions: list[tuple[str, str, str]] = []
    for idx, tx_id in enumerate(tx_ids):
        action = actions[idx] if idx < len(actions) else ""
        label = labels[idx] if idx < len(labels) else "Credit Card"
        if not tx_id or not action or action == "skip":
            continue
        decisions.append((tx_id, action, label))

    if not decisions:
        set_flash(
            request,
            err="Choose Exclude or Count as Spending on at least one checking payment row first.",
        )
        return _safe_transactions_redirect(return_qs, extra={"cc_open": "1"}, anchor="cc-payments")

    excluded_cnt, counted_cnt = store.apply_cc_payment_decisions(decisions)
    parts: list[str] = []
    if excluded_cnt > 0:
        parts.append(f"excluded {excluded_cnt} payment(s) as transfers")
    if counted_cnt > 0:
        parts.append(f"counted {counted_cnt} payment(s) as spending")
    if parts:
        set_flash(request, ok="Updated checking CC payments: " + " and ".join(parts) + ".")
    else:
        set_flash(request, ok="No checking CC payment rows needed changes.")
    return _safe_transactions_redirect(return_qs, extra={"cc_open": "1"}, anchor="cc-payments")


@router.post("/transactions/double-count/exclude")
async def expenses_double_count_exclude(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")
    try:
        tax_year = parse_int(fstr(form, "tax_year"), "Tax Year")
        excluded = store.exclude_double_count_cc_autopays(tax_year)
        set_flash(
            request,
            ok=(
                f"Double-Count Guard: excluded {excluded} checking CC autopay row(s) "
                f"for {tax_year} (marked Spend Type = Excluded)."
            ),
        )
    except ValueError as exc:
        set_flash(request, err=f"Double-Count Guard error: {exc}")
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/{tx_id}/double-count/dismiss")
async def expenses_double_count_dismiss(
    request: Request, tx_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")
    if store.dismiss_double_count_warning(tx_id):
        set_flash(request, ok="Dismissed Double-Count Guard warning for this row.")
    else:
        set_flash(request, err="Transaction not found.")
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/save-rule")
async def expenses_transaction_save_rule(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    return_qs = fstr(form, "return_qs")
    wants_json = wants_json_response(request)

    try:
        existing_id = fstr(form, "rule_id")
        existing_rule = store.get_categorization_rule(existing_id) if existing_id else None
        default_prio = existing_rule.priority if existing_rule is not None else 60
        priority = parse_int(
            fstr(form, "priority", str(default_prio)),
            "Priority",
            default=default_prio,
        )
        source_bank_raw = fstr(form, "source_bank")
        acct_kind_raw = fstr(form, "account_kind")
        elig_exp_raw = fstr(form, "eligible_expense")
        elig_dep_raw = fstr(form, "eligible_deposit")
        min_amt = (
            parse_optional_amount_bound(fstr(form, "min_amount_usd"), "Min Amount (USD)")
            if "min_amount_usd" in form
            else (existing_rule.min_amount_usd if existing_rule is not None else None)
        )
        max_amt = (
            parse_optional_amount_bound(fstr(form, "max_amount_usd"), "Max Amount (USD)")
            if "max_amount_usd" in form
            else (existing_rule.max_amount_usd if existing_rule is not None else None)
        )
        rule = CategorizationRule(
            id=existing_rule.id if existing_rule is not None else uuid.uuid4().hex,
            name=fstr(form, "name") or (existing_rule.name if existing_rule else ""),
            priority=priority,
            source_bank=source_bank_raw or None,
            account_kind=AccountKind(acct_kind_raw) if acct_kind_raw else None,
            direction=RuleDirection(fstr(form, "direction", RuleDirection.WITHDRAWAL.value)),
            match_mode=RuleMatchMode(fstr(form, "match_mode", RuleMatchMode.CONTAINS.value)),
            pattern=fstr(form, "pattern"),
            match_issuer_category=fbool(form, "match_issuer_category"),
            min_amount_usd=min_amt,
            max_amount_usd=max_amt,
            expense_type=resolve_custom_category(form, "expense_type", "expense_type_custom")
            or None,
            eligible_expense=EligibilityStatus(elig_exp_raw) if elig_exp_raw else None,
            deposit_type=fstr(form, "deposit_type") or None,
            eligible_deposit=DepositEligibility(elig_dep_raw) if elig_dep_raw else None,
            is_cc_autopay_rule=fbool(form, "is_cc_autopay_rule"),
            enabled=True,
        )
        store.upsert_categorization_rule(rule)
        verb = "Updated" if existing_rule is not None else "Saved"
        msg = f"{verb} auto-rule '{rule.name}'."
        updated_rows: list[BankTransaction] = []
        updated_count = 0
        if fbool(form, "apply_to_all_matching"):
            updated_rows = store.apply_single_rule_to_transactions_detailed(
                rule, include_manual=fbool(form, "include_manual")
            )
            updated_count = len(updated_rows)
            msg += f" Applied to {updated_count} matching transaction(s)."
        elif fbool(form, "apply_now"):
            updated_count = store.reapply_rules_to_transactions(include_all_non_manual=False)
            msg += f" Applied immediately to {updated_count} unreviewed transaction(s)."
        if wants_json:
            counts = _compute_live_unreviewed_counts(store, return_qs)
            return JSONResponse(
                {
                    "ok": True,
                    "message": msg,
                    "rule_id": rule.id,
                    "updated_count": updated_count,
                    "updated_rows": [_serialize_tx_patch(t) for t in updated_rows],
                    **counts,
                }
            )
        set_flash(request, ok=msg)
    except ValidationError as exc:
        err_msg = f"Rule validation error: {format_validation_error(exc)}"
        if wants_json:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        set_flash(request, err=err_msg)
    except ValueError as exc:
        err_msg = f"Rule error: {exc}"
        if wants_json:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        set_flash(request, err=err_msg)
    return _safe_transactions_redirect(return_qs)


@router.post("/transactions/apply-similar")
async def expenses_transactions_apply_similar(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    """Apply tags to similar rows matching pattern(s), with or without saving rule(s)."""
    return_qs = fstr(form, "return_qs")
    wants_json = wants_json_response(request)

    patterns = [str(v).strip() for v in form.getlist("patterns") if str(v).strip()]
    if not patterns:
        single_pat = fstr(form, "pattern")
        if single_pat:
            patterns = [single_pat]

    existing_rule_ids = [str(v).strip() for v in form.getlist("existing_rule_ids")]
    if not existing_rule_ids:
        single_rid = fstr(form, "existing_rule_id")
        if single_rid:
            existing_rule_ids = [single_rid]

    if not patterns:
        err_msg = "Enter a merchant pattern (at least 3 characters) to match similar rows."
        if wants_json:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        set_flash(request, err=err_msg)
        return _safe_transactions_redirect(return_qs)

    save_rule = fbool(form, "save_rule")
    include_manual = fbool(form, "include_manual")
    source_bank_raw = fstr(form, "source_bank")
    acct_kind_raw = fstr(form, "account_kind")
    exp_type = resolve_custom_category(form, "expense_type", "expense_type_custom")
    elig_exp_raw = fstr(form, "eligible_expense")
    dep_type = fstr(form, "deposit_type")
    elig_dep_raw = fstr(form, "eligible_deposit")
    exclude_ids = {str(v).strip() for v in form.getlist("exclude_tx_ids") if str(v).strip()}

    try:
        direction = RuleDirection(fstr(form, "direction", RuleDirection.WITHDRAWAL.value))
        acct_kind = AccountKind(acct_kind_raw) if acct_kind_raw else None
        elig_exp = EligibilityStatus(elig_exp_raw) if elig_exp_raw else None
        elig_dep = DepositEligibility(elig_dep_raw) if elig_dep_raw else None
    except ValueError as exc:
        err_msg = f"Invalid similar-row filter or tag value: {exc}"
        if wants_json:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        set_flash(request, err=err_msg)
        return _safe_transactions_redirect(return_qs)

    updated_by_id: dict[str, BankTransaction] = {}
    rules_saved = 0
    rules_updated = 0

    try:
        for idx, pat in enumerate(patterns):
            if len(pat) < 3:
                continue
            if save_rule:
                rid = existing_rule_ids[idx] if idx < len(existing_rule_ids) else ""
                existing_rule = store.get_categorization_rule(rid) if rid else None
                rule = CategorizationRule(
                    id=existing_rule.id if existing_rule is not None else uuid.uuid4().hex,
                    name=(existing_rule.name if existing_rule is not None else pat[:40]),
                    priority=existing_rule.priority if existing_rule is not None else 60,
                    source_bank=source_bank_raw or None,
                    account_kind=acct_kind,
                    direction=direction,
                    match_mode=RuleMatchMode.CONTAINS,
                    pattern=pat,
                    expense_type=exp_type or None,
                    eligible_expense=elig_exp,
                    deposit_type=dep_type or None,
                    eligible_deposit=elig_dep,
                    enabled=True,
                )
                store.upsert_categorization_rule(rule)
                if existing_rule is not None:
                    rules_updated += 1
                else:
                    rules_saved += 1
                applied = store.apply_single_rule_to_transactions_detailed(
                    rule, include_manual=include_manual
                )
            else:
                applied = store.apply_tags_to_similar_transactions(
                    pattern=pat,
                    direction=direction,
                    source_bank=source_bank_raw or None,
                    account_kind=acct_kind,
                    expense_type=exp_type if exp_type else None,
                    eligible_expense=elig_exp,
                    deposit_type=dep_type if dep_type else None,
                    eligible_deposit=elig_dep,
                    include_manual=include_manual,
                    exclude_tx_ids=exclude_ids,
                )
            for row in applied:
                updated_by_id[row.id] = row
    except (ValidationError, ValueError) as exc:
        err_msg = (
            f"Rule validation error: {format_validation_error(exc)}"
            if isinstance(exc, ValidationError)
            else f"Apply error: {exc}"
        )
        if wants_json:
            return JSONResponse({"ok": False, "error": err_msg}, status_code=400)
        set_flash(request, err=err_msg)
        return _safe_transactions_redirect(return_qs)

    updated_rows = list(updated_by_id.values())
    updated_count = len(updated_rows)
    if save_rule:
        rule_parts: list[str] = []
        if rules_saved > 0:
            rule_parts.append(f"Saved {rules_saved} auto-rule(s)")
        if rules_updated > 0:
            rule_parts.append(f"Updated {rules_updated} auto-rule(s)")
        prefix = " & ".join(rule_parts) or "Saved auto-rule"
        msg = f"{prefix} and applied to {updated_count} matching transaction(s)."
    else:
        msg = f"Updated {updated_count} similar transaction(s) (no rule saved)."

    if wants_json:
        counts = _compute_live_unreviewed_counts(store, return_qs)
        return JSONResponse(
            {
                "ok": True,
                "message": msg,
                "save_rule": save_rule,
                "rules_saved": rules_saved,
                "rules_updated": rules_updated,
                "updated_count": updated_count,
                "updated_rows": [_serialize_tx_patch(t) for t in updated_rows],
                **counts,
            }
        )
    set_flash(request, ok=msg)
    return _safe_transactions_redirect(return_qs)


@router.get("/transactions/similar-preview")
def expenses_transactions_similar_preview(
    store: StoreDep,
    pattern: str = "",
    direction: str = "withdrawal",
    source_bank: str = "",
    account_kind: str = "",
    expense_type: str = "",
    eligible_expense: str = "",
    deposit_type: str = "",
    eligible_deposit: str = "",
    exclude_tx_id: str = "",
) -> JSONResponse:
    """Live preview of matching similar transactions when editing a suggestion pattern."""
    is_wdr = direction != "deposit"
    try:
        acct_kind = AccountKind(account_kind.strip()) if account_kind.strip() else None
        elig_exp = (
            EligibilityStatus(eligible_expense.strip()) if eligible_expense.strip() else None
        )
        elig_dep = (
            DepositEligibility(eligible_deposit.strip()) if eligible_deposit.strip() else None
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    sim = store.find_similar_transactions(
        pattern=pattern.strip(),
        is_withdrawal=is_wdr,
        exclude_tx_ids={exclude_tx_id.strip()} if exclude_tx_id.strip() else None,
        source_bank=source_bank.strip() or None,
        account_kind=acct_kind,
        target_expense_type=expense_type.strip(),
        target_eligible_expense=elig_exp if is_wdr else None,
        target_deposit_type=deposit_type.strip(),
        target_eligible_deposit=elig_dep if not is_wdr else None,
        sample_limit=6,
    )
    return JSONResponse(
        {
            "ok": True,
            "pattern": pattern.strip(),
            "matching_count": int(sim["total_count"]),
            "matching_total_usd": str(sim["total_usd"]),
            "non_manual_count": int(sim["non_manual_count"]),
            "manual_count": int(sim["manual_count"]),
            "samples": sim["samples"],
            "existing_rule_id": sim["existing_rule_id"],
            "existing_rule_name": sim["existing_rule_name"],
        }
    )


@router.post("/transactions/quick-triage/apply-all")
async def expenses_transactions_quick_triage_apply_all(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    """Batch-save all filled Quick-Triage merchant rules and keep the triage panel open."""
    return_qs = fstr(form, "return_qs")

    patterns = [str(v).strip() for v in form.getlist("qt_pattern")]
    banks = [str(v).strip() for v in form.getlist("qt_source_bank")]
    kinds = [str(v).strip() for v in form.getlist("qt_account_kind")]
    exp_types = [str(v).strip() for v in form.getlist("qt_expense_type")]
    exp_customs = [str(v).strip() for v in form.getlist("qt_expense_type_custom")]
    eligs = [str(v).strip() for v in form.getlist("qt_eligible_expense")]

    rules_saved = 0
    tx_updated = 0
    errors: list[str] = []

    for idx, pat in enumerate(patterns):
        raw_cat = exp_types[idx] if idx < len(exp_types) else ""
        custom_cat = exp_customs[idx] if idx < len(exp_customs) else ""
        resolved_cat = custom_cat if raw_cat == "__custom__" else raw_cat
        elig_raw = eligs[idx] if idx < len(eligs) else ""

        if not resolved_cat and not elig_raw:
            continue
        if not pat:
            continue

        src_bank = banks[idx] if idx < len(banks) else ""
        kind_raw = kinds[idx] if idx < len(kinds) else AccountKind.BANK.value
        try:
            rule = CategorizationRule(
                id=uuid.uuid4().hex,
                name=pat[:40],
                priority=70,
                source_bank=src_bank or None,
                account_kind=AccountKind(kind_raw) if kind_raw else None,
                direction=RuleDirection.WITHDRAWAL,
                match_mode=RuleMatchMode.CONTAINS,
                pattern=pat,
                expense_type=resolved_cat or None,
                eligible_expense=EligibilityStatus(elig_raw) if elig_raw else None,
                enabled=True,
            )
            store.upsert_categorization_rule(rule)
            rules_saved += 1
            tx_updated += store.apply_single_rule_to_transactions(rule, include_manual=False)
        except (ValidationError, ValueError) as exc:
            errors.append(f"{pat}: {exc}")

    if rules_saved > 0:
        msg = (
            f"Saved {rules_saved} auto-rule(s) and categorized "
            f"{tx_updated} matching transaction(s)."
        )
        if errors:
            msg += f" ({len(errors)} row(s) skipped due to validation errors.)"
        set_flash(request, ok=msg)
    elif errors:
        set_flash(request, err=f"Quick-Triage error: {'; '.join(errors[:3])}")
    else:
        set_flash(
            request,
            err="Select an Expense Type (or Spend Type) on at least one Quick-Triage row first.",
        )
    return _safe_transactions_redirect(return_qs, extra={"triage": "1"}, anchor="quick-triage")
