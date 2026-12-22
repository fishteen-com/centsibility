"""Spending Analyzer routes: Travel Trips CRUD & 1-click Travel Reclassification."""

from __future__ import annotations

import uuid
from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError

from centsibility.domain.expenses.taxonomy import (
    STARTER_EXPENSE_TYPES,
    default_bucket_for_category,
    default_parent_for_category,
)
from centsibility.domain.expenses.trips import (
    TRAVEL_EXPENSE_TYPES,
    build_trip_review_report,
    summarize_travel_trips,
)
from centsibility.storage.models import EligibilityStatus, TravelTrip
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.expenses._common import (
    expense_type_options_from_tree,
    load_category_tree,
    resolve_custom_category,
)
from centsibility.web.forms import (
    fbool,
    format_validation_error,
    fstr,
    parse_date,
    set_flash,
)
from centsibility.web.templating import templates

router = APIRouter()

_TRIP_LOOKBACK_CHOICES: tuple[tuple[int, str], ...] = (
    (90, "3 months before (+14d after)"),
    (180, "6 months before (+14d after)"),
    (365, "12 months before (+14d after)"),
)
_ALLOWED_TRIP_LOOKBACKS: frozenset[int] = frozenset(d for d, _ in _TRIP_LOOKBACK_CHOICES)


def _build_trip_category_options(existing_types: list[str]) -> list[str]:
    """Order Travel subcategories first, followed by all other available expense types."""
    all_cats = set(STARTER_EXPENSE_TYPES) | set(existing_types)
    travel_first = list(TRAVEL_EXPENSE_TYPES)
    travel_seen = {c.lower() for c in travel_first}
    extra_travel = sorted(
        (
            c
            for c in all_cats
            if c.lower() not in travel_seen and default_parent_for_category(c) == "Travel"
        ),
        key=str.lower,
    )
    travel_seen.update(c.lower() for c in extra_travel)
    others = sorted((c for c in all_cats if c.lower() not in travel_seen), key=str.lower)
    return travel_first + extra_travel + others


@router.get("/trips", response_class=HTMLResponse)
def expenses_trips_view(
    request: Request,
    store: StoreDep,
    trip: str = "",
    edit_trip: str = "",
    show_all: str = "",
    lookback: int = 180,
    pre_q: str = "",
) -> Response:
    trips = store.list_travel_trips()
    all_txs = store.list_bank_transactions(include_split_parents=False)
    group_overrides = store.list_category_group_overrides()
    dismissed_by_trip = store.list_dismissed_trip_tx_ids()
    trip_summaries = summarize_travel_trips(
        trips, all_txs, group_overrides=group_overrides, dismissed_by_trip=dismissed_by_trip
    )

    selected_trip_obj = store.get_travel_trip(trip.strip()) if trip.strip() else None
    show_all_flag = show_all.strip().lower() in {"1", "true", "yes", "on"}
    safe_lookback = lookback if lookback in _ALLOWED_TRIP_LOOKBACKS else 180
    clean_pre_q = pre_q.strip()
    review_report = (
        build_trip_review_report(
            selected_trip_obj,
            all_txs,
            show_all=show_all_flag,
            group_overrides=group_overrides,
            lookback_days=safe_lookback,
            prebooked_search=clean_pre_q,
            dismissed_tx_ids=dismissed_by_trip.get(selected_trip_obj.id, set()),
        )
        if selected_trip_obj is not None
        else None
    )

    editing_trip = store.get_travel_trip(edit_trip.strip()) if edit_trip.strip() else None
    _, flat_cat_nodes, _, _ = load_category_tree(store)
    trip_category_options = _build_trip_category_options(
        expense_type_options_from_tree(flat_cat_nodes)
    )

    return templates.TemplateResponse(
        request,
        "expenses_trips.html",
        {
            "trip_summaries": trip_summaries,
            "review_report": review_report,
            "editing_trip": editing_trip,
            "trip_category_options": trip_category_options,
            "lookback_choices": _TRIP_LOOKBACK_CHOICES,
            "eligibility_options": [
                EligibilityStatus.DISCRETIONARY,
                EligibilityStatus.FIXED,
                EligibilityStatus.MAYBE,
                EligibilityStatus.EXCLUDED,
            ],
        },
    )


@router.post("/trips/save")
async def expenses_trips_save(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    trip_id = fstr(form, "trip_id") or uuid.uuid4().hex
    name = fstr(form, "name")
    location = fstr(form, "location")
    notes = fstr(form, "notes")
    try:
        start_d = parse_date(fstr(form, "start_date"), "Start Date")
        end_d = parse_date(fstr(form, "end_date"), "End Date")
        if start_d is None or end_d is None:
            raise ValueError("Both Start Date and End Date are required.")
        trip = TravelTrip(
            id=trip_id,
            name=name,
            location=location,
            start_date=start_d,
            end_date=end_d,
            notes=notes,
        )
    except (ValueError, ValidationError) as exc:
        msg = format_validation_error(exc) if isinstance(exc, ValidationError) else str(exc)
        set_flash(request, err=f"Could not save trip: {msg}")
        return RedirectResponse("/expenses/trips#trip-form", status_code=303)

    existing_trip = store.get_travel_trip(trip.id)
    store.upsert_travel_trip(trip)
    renamed_count = 0
    if (
        existing_trip is not None
        and existing_trip.name.strip().lower() != trip.name.strip().lower()
    ):
        renamed_count = store.rename_trip_comment_tags(existing_trip.name, trip.name)
    rename_note = (
        f" Updated trip tag on {renamed_count} tagged transaction(s)."
        if renamed_count > 0
        else ""
    )
    set_flash(
        request,
        ok=(
            f"Saved trip {trip.name!r} ({trip.start_date.isoformat()} to "
            f"{trip.end_date.isoformat()}).{rename_note} Review candidate transactions below."
        ),
    )
    return RedirectResponse(
        f"/expenses/trips?{urlencode({'trip': trip.id})}#trip-review",
        status_code=303,
    )


@router.post("/trips/{trip_id}/delete")
async def expenses_trips_delete(
    request: Request, trip_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    existing = store.get_travel_trip(trip_id)
    if store.delete_travel_trip(trip_id):
        label = existing.name if existing is not None else trip_id
        set_flash(
            request,
            ok=f"Deleted trip {label!r} (existing transaction tags were preserved).",
        )
    else:
        set_flash(request, err="Trip not found.")
    return RedirectResponse("/expenses/trips", status_code=303)


@router.post("/trips/{trip_id}/apply")
async def expenses_trips_apply(
    request: Request, trip_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    trip = store.get_travel_trip(trip_id)
    if trip is None:
        set_flash(request, err="Trip not found.")
        return RedirectResponse("/expenses/trips", status_code=303)

    show_all_flag = fbool(form, "show_all")
    lookback_raw = fstr(form, "lookback")
    pre_q_raw = fstr(form, "pre_q")
    anchor_raw = fstr(form, "anchor", "trip-review")
    safe_anchor = "trip-prebooked" if anchor_raw == "trip-prebooked" else "trip-review"
    selected_ids = [str(v).strip() for v in form.getlist("trip_tx_id") if str(v).strip()]

    params: dict[str, str] = {"trip": trip.id}
    if show_all_flag:
        params["show_all"] = "1"
    if lookback_raw.isdigit() and int(lookback_raw) in _ALLOWED_TRIP_LOOKBACKS:
        params["lookback"] = lookback_raw
    if pre_q_raw:
        params["pre_q"] = pre_q_raw
    redirect_url = f"/expenses/trips?{urlencode(params)}#{safe_anchor}"

    if not selected_ids:
        set_flash(request, err="Select at least one transaction to tag to this trip.")
        return RedirectResponse(redirect_url, status_code=303)

    bucket_overrides = store.get_category_default_buckets()
    updates: list[tuple[str, str, EligibilityStatus]] = []
    for tx_id in selected_ids:
        cat = resolve_custom_category(form, f"trip_cat_{tx_id}", f"trip_cat_custom_{tx_id}")
        if not cat:
            continue
        elig_raw = fstr(form, f"trip_elig_{tx_id}", EligibilityStatus.DISCRETIONARY.value)
        try:
            elig = EligibilityStatus(elig_raw)
        except ValueError:
            elig = default_bucket_for_category(cat, bucket_overrides=bucket_overrides)
        updates.append((tx_id, cat, elig))

    if not updates:
        set_flash(request, err="No valid target categories were selected.")
        return RedirectResponse(redirect_url, status_code=303)

    updated_count = store.apply_trip_reclassifications(
        updates,
        trip_name_tag=trip.name,
    )
    set_flash(
        request,
        ok=(
            f"Tagged {updated_count} transaction(s) to trip {trip.name!r} "
            "(locked as manual overrides so rule re-runs preserve them)."
        ),
    )
    return RedirectResponse(redirect_url, status_code=303)


@router.post("/trips/{trip_id}/untag/{tx_id}")
async def expenses_trips_untag(
    request: Request, trip_id: str, tx_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    trip = store.get_travel_trip(trip_id)
    if trip is None:
        set_flash(request, err="Trip not found.")
        return RedirectResponse("/expenses/trips", status_code=303)

    show_all_flag = fbool(form, "show_all")
    params: dict[str, str] = {"trip": trip.id}
    if show_all_flag:
        params["show_all"] = "1"
    redirect_url = f"/expenses/trips?{urlencode(params)}#trip-review"

    if store.untag_transaction_from_trip(tx_id, trip.name):
        set_flash(request, ok=f"Removed transaction from trip {trip.name!r}.")
    else:
        set_flash(request, err="Transaction was not tagged to this trip.")
    return RedirectResponse(redirect_url, status_code=303)


@router.post("/trips/{trip_id}/dismiss")
async def expenses_trips_dismiss(
    request: Request, trip_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    trip = store.get_travel_trip(trip_id)
    if trip is None:
        set_flash(request, err="Trip not found.")
        return RedirectResponse("/expenses/trips", status_code=303)

    show_all_flag = fbool(form, "show_all")
    lookback_raw = fstr(form, "lookback")
    pre_q_raw = fstr(form, "pre_q")
    anchor_raw = fstr(form, "anchor", "trip-review")
    safe_anchor = "trip-prebooked" if anchor_raw == "trip-prebooked" else "trip-review"
    dismiss_all = fbool(form, "dismiss_all")

    params: dict[str, str] = {"trip": trip.id}
    if show_all_flag:
        params["show_all"] = "1"
    if lookback_raw.isdigit() and int(lookback_raw) in _ALLOWED_TRIP_LOOKBACKS:
        params["lookback"] = lookback_raw
    if pre_q_raw:
        params["pre_q"] = pre_q_raw
    redirect_url = f"/expenses/trips?{urlencode(params)}#{safe_anchor}"

    if dismiss_all:
        tx_ids = [str(v).strip() for v in form.getlist("all_candidate_tx_id") if str(v).strip()]
    else:
        tx_ids = [str(v).strip() for v in form.getlist("trip_tx_id") if str(v).strip()]

    if not tx_ids:
        set_flash(request, err="Select at least one transaction to dismiss.")
        return RedirectResponse(redirect_url, status_code=303)

    count = store.dismiss_trip_transactions(trip.id, tx_ids)
    set_flash(
        request,
        ok=f"Dismissed {count} transaction(s) as not part of {trip.name!r}.",
    )
    return RedirectResponse(redirect_url, status_code=303)


@router.post("/trips/{trip_id}/restore-dismissed")
async def expenses_trips_restore_dismissed(
    request: Request, trip_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    trip = store.get_travel_trip(trip_id)
    if trip is None:
        set_flash(request, err="Trip not found.")
        return RedirectResponse("/expenses/trips", status_code=303)
    restored = store.clear_dismissed_trip_transactions(trip.id)
    set_flash(request, ok=f"Restored {restored} dismissed transaction(s) for {trip.name!r}.")
    return RedirectResponse(f"/expenses/trips?trip={trip.id}#trip-review", status_code=303)
