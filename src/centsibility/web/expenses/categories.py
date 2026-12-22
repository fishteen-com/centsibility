"""Spending Analyzer routes: Arbitrary-depth Category Tree Management (/expenses/categories)."""

from __future__ import annotations

from urllib.parse import urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from centsibility.domain.expenses.taxonomy import normalize_category_key
from centsibility.storage.models import EligibilityStatus
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.expenses._common import load_category_tree
from centsibility.web.forms import fbool, fstr, set_flash
from centsibility.web.templating import templates

router = APIRouter()


@router.get("/categories", response_class=HTMLResponse)
def expenses_categories_view(
    request: Request,
    store: StoreDep,
    edit: str = "",
    merge: str = "",
) -> Response:
    roots, flat_nodes, by_key, _configs = load_category_tree(store)
    usage_counts = store.get_category_usage_counts()

    # Compute rolled-up subtree transaction counts for each node
    subtree_tx_counts: dict[str, int] = {}
    for node in flat_nodes:
        direct_tx = usage_counts.get(node.key, (0, 0, 0))[0]
        desc_tx = sum(usage_counts.get(dk, (0, 0, 0))[0] for dk in node.descendant_keys)
        subtree_tx_counts[node.key] = direct_tx + desc_tx

    edit_key = normalize_category_key(edit)
    editing_node = by_key.get(edit_key) if edit_key else None
    merge_key = normalize_category_key(merge)
    merging_node = by_key.get(merge_key) if merge_key else None

    max_depth = max((n.depth + 1 for n in flat_nodes), default=0)
    custom_count = sum(
        1
        for n in flat_nodes
        if n.is_custom_parent or n.is_custom_bucket or not n.is_builtin
    )

    return templates.TemplateResponse(
        request,
        "expenses_categories.html",
        {
            "root_nodes": roots,
            "tree_nodes": flat_nodes,
            "nodes_by_key": by_key,
            "usage_counts": usage_counts,
            "subtree_tx_counts": subtree_tx_counts,
            "editing_node": editing_node,
            "merging_node": merging_node,
            "total_categories": len(flat_nodes),
            "top_level_count": len(roots),
            "max_depth": max_depth,
            "custom_count": custom_count,
            "eligibility_options": [
                EligibilityStatus.FIXED,
                EligibilityStatus.DISCRETIONARY,
                EligibilityStatus.MAYBE,
                EligibilityStatus.EXCLUDED,
                EligibilityStatus.UNREVIEWED,
            ],
        },
    )


@router.post("/categories/create")
async def expenses_categories_create(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    name = fstr(form, "name")
    parent_key = fstr(form, "parent_key")
    bucket_raw = fstr(form, "default_bucket")
    try:
        bucket = EligibilityStatus(bucket_raw) if bucket_raw else None
        created = store.create_expense_category(
            name=name,
            parent_key=parent_key,
            default_bucket=bucket,
        )
        set_flash(request, ok=f"Created category '{created.name}'.")
    except ValueError as exc:
        set_flash(request, err=f"Could not create category: {exc}")
    return RedirectResponse("/expenses/categories", status_code=303)


@router.post("/categories/save-tree")
async def expenses_categories_save_tree(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    keys = [str(v).strip() for v in form.getlist("cat_key")]
    names = [str(v).strip() for v in form.getlist("cat_name")]
    parents = [str(v).strip() for v in form.getlist("cat_parent_key")]
    buckets = [str(v).strip() for v in form.getlist("cat_default_bucket")]

    updates: list[tuple[str, str, str, EligibilityStatus | None]] = []
    try:
        for idx, ck in enumerate(keys):
            if not ck:
                continue
            cname = names[idx] if idx < len(names) else ck
            pk = parents[idx] if idx < len(parents) else ""
            braw = buckets[idx] if idx < len(buckets) else ""
            bucket = EligibilityStatus(braw) if braw else None
            updates.append((ck, cname, pk, bucket))
        store.save_expense_category_tree(updates)
        set_flash(request, ok="Saved category tree hierarchy and default spend types.")
    except ValueError as exc:
        set_flash(request, err=f"Could not save category tree: {exc}")
    return RedirectResponse("/expenses/categories", status_code=303)


@router.post("/categories/update")
async def expenses_categories_update(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    old_key = fstr(form, "old_key")
    new_name = fstr(form, "new_name")
    parent_key = fstr(form, "parent_key")
    bucket_raw = fstr(form, "default_bucket")
    try:
        bucket = EligibilityStatus(bucket_raw) if bucket_raw else None
        updated, tx_cnt, rule_cnt, recon_cnt = store.update_expense_category(
            old_key=old_key,
            new_name=new_name,
            parent_key=parent_key,
            default_bucket=bucket,
        )
        parts: list[str] = [f"Updated category '{updated.name}'."]
        cascaded: list[str] = []
        if tx_cnt > 0:
            cascaded.append(f"{tx_cnt} transaction(s)")
        if rule_cnt > 0:
            cascaded.append(f"{rule_cnt} rule(s)")
        if recon_cnt > 0:
            cascaded.append(f"{recon_cnt} reconciliation bucket(s)")
        if cascaded:
            parts.append("Cascaded rename to " + ", ".join(cascaded) + ".")
        set_flash(request, ok=" ".join(parts))
        return RedirectResponse("/expenses/categories", status_code=303)
    except ValueError as exc:
        set_flash(request, err=f"Could not update category: {exc}")
        qs = urlencode({"edit": old_key}) if old_key else ""
        target = f"/expenses/categories?{qs}" if qs else "/expenses/categories"
        return RedirectResponse(target, status_code=303)


@router.post("/categories/merge")
async def expenses_categories_merge(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    source_key = fstr(form, "source_key")
    target_key = fstr(form, "target_key")
    try:
        _, _, by_key, _ = load_category_tree(store)
        src_k = normalize_category_key(source_key)
        tgt_k = normalize_category_key(target_key)
        src_label = by_key[src_k].name if src_k in by_key else source_key
        tgt_label = by_key[tgt_k].name if tgt_k in by_key else target_key
        tx_cnt, rule_cnt, recon_cnt, child_cnt = store.merge_expense_categories(
            source_key=source_key,
            target_key=target_key,
        )
        details: list[str] = []
        if tx_cnt:
            details.append(f"{tx_cnt} transaction(s)")
        if rule_cnt:
            details.append(f"{rule_cnt} rule(s)")
        if recon_cnt:
            details.append(f"{recon_cnt} reconciliation bucket(s)")
        if child_cnt:
            details.append(f"{child_cnt} subcategory(ies)")
        suffix = f" ({', '.join(details)} moved)" if details else ""
        set_flash(request, ok=f"Merged '{src_label}' into '{tgt_label}'{suffix}.")
        return RedirectResponse("/expenses/categories", status_code=303)
    except ValueError as exc:
        set_flash(request, err=f"Could not merge categories: {exc}")
        qs = urlencode({"merge": source_key}) if source_key else ""
        target = f"/expenses/categories?{qs}" if qs else "/expenses/categories"
        return RedirectResponse(target, status_code=303)


@router.post("/categories/delete")
async def expenses_categories_delete(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    source_key = fstr(form, "source_key")
    uncategorize = fbool(form, "uncategorize")
    try:
        _, _, by_key, _ = load_category_tree(store)
        src_k = normalize_category_key(source_key)
        src_label = by_key[src_k].name if src_k in by_key else source_key
        tx_cnt, rule_cnt, recon_cnt, child_cnt = store.delete_expense_category(
            source_key=source_key,
            uncategorize=uncategorize,
        )
        notes: list[str] = []
        if tx_cnt:
            notes.append(f"uncategorized {tx_cnt} transaction(s)")
        if rule_cnt:
            notes.append(f"cleared {rule_cnt} rule(s)")
        if recon_cnt:
            notes.append(f"unlinked {recon_cnt} reconciliation bucket(s)")
        if child_cnt:
            notes.append(f"moved {child_cnt} subcategory(ies) up")
        suffix = f" ({'; '.join(notes)})" if notes else ""
        set_flash(request, ok=f"Deleted category '{src_label}'{suffix}.")
        return RedirectResponse("/expenses/categories", status_code=303)
    except ValueError as exc:
        set_flash(request, err=str(exc))
        qs = urlencode({"merge": source_key}) if source_key else ""
        target = f"/expenses/categories?{qs}" if qs else "/expenses/categories"
        return RedirectResponse(target, status_code=303)


@router.post("/categories/reset")
async def expenses_categories_reset(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    cleared = store.reset_expense_categories()
    set_flash(
        request,
        ok=(
            f"Reset {cleared} category customization(s) back to built-in defaults."
            if cleared > 0
            else "Category tree is already using built-in defaults."
        ),
    )
    return RedirectResponse("/expenses/categories", status_code=303)
