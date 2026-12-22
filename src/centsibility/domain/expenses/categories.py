"""Arbitrary-depth expense category tree resolution, cycle validation, and editor helpers."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from centsibility.domain.expenses.models import EligibilityStatus, ExpenseCategoryConfig
from centsibility.domain.expenses.taxonomy import (
    BUILTIN_PARENT_GROUPS,
    ELIGIBILITY_ORDER,
    canonical_builtin_display_map,
    default_bucket_for_category,
    default_parent_for_category,
    default_parent_key_for_category,
    display_category,
    normalize_category_key,
    slugify_dom_id,
)


def validate_category_parent_map(
    parent_map: dict[str, str],
    display_names: dict[str, str] | None = None,
) -> None:
    """Validate that `parent_map` (`{child_key: parent_key_or_empty}`) contains no cycles."""
    for start_key in parent_map:
        cur = normalize_category_key(parent_map.get(start_key, ""))
        visited = {start_key}
        while cur:
            if cur in visited:
                lbl = (display_names or {}).get(start_key, start_key)
                raise ValueError(
                    f"Circular category nesting detected involving '{lbl}'. "
                    "A category cannot be nested under itself or one of its subcategories."
                )
            visited.add(cur)
            cur = normalize_category_key(parent_map.get(cur, ""))


def resolve_ancestor_chain(
    raw_expense_type: str,
    *,
    category_configs: dict[str, ExpenseCategoryConfig] | None = None,
    group_overrides: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Return `[(norm_key, display_name), ...]` from top-level root down to `raw_expense_type`."""
    display = display_category(raw_expense_type)
    key = normalize_category_key(raw_expense_type)
    if not key:
        return [("", display)]

    norm_configs: dict[str, ExpenseCategoryConfig] = (
        {normalize_category_key(k): v for k, v in category_configs.items()}
        if category_configs
        else {}
    )
    norm_overrides: dict[str, str] = (
        {
            normalize_category_key(k): " ".join(v.strip().split())
            for k, v in group_overrides.items()
        }
        if group_overrides
        else {}
    )
    builtin_names = canonical_builtin_display_map()

    def _display_for(k: str, fallback: str) -> str:
        if k in norm_configs and norm_configs[k].name.strip():
            return " ".join(norm_configs[k].name.strip().split())
        if k in builtin_names:
            return builtin_names[k]
        return " ".join(fallback.strip().split()) or fallback

    chain_rev: list[tuple[str, str]] = [(key, _display_for(key, display))]
    visited = {key}
    cur_key = key
    cur_label = chain_rev[0][1]

    while True:
        next_key = ""
        next_label = ""
        if cur_key in norm_overrides:
            ov = norm_overrides[cur_key]
            if ov:
                next_key = normalize_category_key(ov)
                next_label = _display_for(next_key, ov)
        elif cur_key in norm_configs and norm_configs[cur_key].parent_key is not None:
            pk = normalize_category_key(norm_configs[cur_key].parent_key or "")
            if pk:
                next_key = pk
                next_label = _display_for(pk, norm_configs[cur_key].parent_key or pk)
        else:
            bp = default_parent_for_category(cur_label)
            pk = normalize_category_key(bp)
            if pk and pk != cur_key:
                next_key = pk
                next_label = _display_for(pk, bp)

        if not next_key or next_key in visited:
            break
        visited.add(next_key)
        chain_rev.append((next_key, next_label))
        cur_key = next_key
        cur_label = next_label

    chain_rev.reverse()
    return chain_rev


@dataclass(frozen=True)
class CategoryTreeNode:
    """Resolved node in the arbitrary-depth expense category hierarchy."""

    key: str
    name: str
    parent_key: str
    depth: int
    path: tuple[str, ...]
    node_id: str
    ancestor_ids: tuple[str, ...]
    default_bucket: EligibilityStatus
    builtin_bucket: EligibilityStatus
    default_parent_key: str
    is_custom_parent: bool
    is_custom_bucket: bool
    is_builtin: bool
    descendant_keys: frozenset[str]
    children: tuple[CategoryTreeNode, ...]


def build_category_tree(
    observed_types: Iterable[str] = (),
    *,
    category_configs: dict[str, ExpenseCategoryConfig] | None = None,
    group_overrides: dict[str, str] | None = None,
) -> tuple[tuple[CategoryTreeNode, ...], tuple[CategoryTreeNode, ...], dict[str, CategoryTreeNode]]:
    """Build the full resolved expense category tree.

    Returns `(root_nodes, flattened_dfs_nodes, nodes_by_key)`.
    """
    norm_configs: dict[str, ExpenseCategoryConfig] = (
        {normalize_category_key(k): v for k, v in category_configs.items()}
        if category_configs
        else {}
    )
    norm_overrides: dict[str, str] = (
        {
            normalize_category_key(k): " ".join(v.strip().split())
            for k, v in group_overrides.items()
        }
        if group_overrides
        else {}
    )

    builtin_names = canonical_builtin_display_map()
    builtin_keys = set(builtin_names.keys())

    observed_map: dict[str, str] = {}
    for raw in observed_types:
        cleaned = " ".join(raw.strip().split())
        if not cleaned:
            continue
        k = normalize_category_key(cleaned)
        if k not in observed_map:
            observed_map[k] = cleaned

    # Universe of active keys: built-ins (unless hidden & unused) + active configs + observed
    display_by_key: dict[str, str] = {}
    for k, bname in builtin_names.items():
        cfg = norm_configs.get(k)
        if cfg is not None and cfg.is_hidden and k not in observed_map:
            continue
        display_by_key[k] = cfg.name.strip() if (cfg is not None and cfg.name.strip()) else bname

    for k, cfg in norm_configs.items():
        if cfg.is_hidden and k not in observed_map:
            continue
        display_by_key[k] = " ".join(cfg.name.strip().split()) or display_by_key.get(k, k)

    for k, label in observed_map.items():
        if k not in display_by_key:
            display_by_key[k] = label

    def _ensure_parent_present(pk: str, fallback_label: str) -> None:
        if not pk or pk in display_by_key:
            return
        cfg = norm_configs.get(pk)
        if cfg is not None and cfg.name.strip():
            display_by_key[pk] = " ".join(cfg.name.strip().split())
        elif pk in builtin_names:
            display_by_key[pk] = builtin_names[pk]
        else:
            display_by_key[pk] = " ".join(fallback_label.strip().split()) or pk

    # Resolve parent key for every active node (iterating until parent closure is complete)
    parent_by_key: dict[str, str] = {}
    pending = list(display_by_key.keys())
    while pending:
        k = pending.pop()
        if k in parent_by_key:
            continue
        label = display_by_key[k]
        pk = ""
        if k in norm_overrides:
            ov = norm_overrides[k]
            if ov:
                cand = normalize_category_key(ov)
                if cand != k:
                    pk = cand
                    _ensure_parent_present(pk, ov)
        elif k in norm_configs and norm_configs[k].parent_key is not None:
            cand = normalize_category_key(norm_configs[k].parent_key or "")
            if cand and cand != k:
                pk = cand
                _ensure_parent_present(pk, norm_configs[k].parent_key or cand)
        else:
            cand = default_parent_key_for_category(label)
            if cand and cand != k:
                p_cfg = norm_configs.get(cand)
                if p_cfg is None or not p_cfg.is_hidden or cand in observed_map:
                    pk = cand
                    _ensure_parent_present(pk, default_parent_for_category(label))
        parent_by_key[k] = pk
        if pk and pk not in parent_by_key:
            pending.append(pk)

    # Defensively sever any cycle if corrupted state was ever loaded from disk
    for k in list(parent_by_key.keys()):
        visited = {k}
        cur = parent_by_key[k]
        while cur:
            if cur in visited:
                parent_by_key[k] = ""
                break
            visited.add(cur)
            cur = parent_by_key.get(cur, "")

    children_map: dict[str, list[str]] = {k: [] for k in display_by_key}
    root_keys: list[str] = []
    for k, pk in parent_by_key.items():
        if pk and pk in children_map:
            children_map[pk].append(k)
        else:
            parent_by_key[k] = ""
            root_keys.append(k)

    def _bucket_for(k: str) -> tuple[EligibilityStatus, EligibilityStatus, bool]:
        builtin_b = default_bucket_for_category(display_by_key[k])
        cfg = norm_configs.get(k)
        if cfg is not None and cfg.default_bucket is not None:
            return cfg.default_bucket, builtin_b, cfg.default_bucket is not builtin_b
        return builtin_b, builtin_b, False

    def _sort_key(k: str) -> tuple[int, str]:
        cur_b, _, _ = _bucket_for(k)
        return (ELIGIBILITY_ORDER[cur_b], display_by_key[k].lower())

    root_keys.sort(key=_sort_key)
    for c_list in children_map.values():
        c_list.sort(key=lambda ck: display_by_key[ck].lower())

    counter = [0]
    by_key: dict[str, CategoryTreeNode] = {}

    def _build(
        k: str, depth: int, parent_path: tuple[str, ...], ancestor_ids: tuple[str, ...]
    ) -> CategoryTreeNode:
        label = display_by_key[k]
        node_id = slugify_dom_id(f"cat-{counter[0]}", label)
        counter[0] += 1
        my_path = parent_path + (label,)
        cur_b, builtin_b, is_custom_b = _bucket_for(k)
        def_parent_k = default_parent_key_for_category(label)
        cur_parent_k = parent_by_key[k]
        is_custom_p = cur_parent_k != def_parent_k

        built_children: list[CategoryTreeNode] = []
        desc_keys: set[str] = set()
        for ck in children_map[k]:
            child_node = _build(ck, depth + 1, my_path, ancestor_ids + (node_id,))
            built_children.append(child_node)
            desc_keys.add(child_node.key)
            desc_keys.update(child_node.descendant_keys)

        node = CategoryTreeNode(
            key=k,
            name=label,
            parent_key=cur_parent_k,
            depth=depth,
            path=my_path,
            node_id=node_id,
            ancestor_ids=ancestor_ids,
            default_bucket=cur_b,
            builtin_bucket=builtin_b,
            default_parent_key=def_parent_k,
            is_custom_parent=is_custom_p,
            is_custom_bucket=is_custom_b,
            is_builtin=k in builtin_keys,
            descendant_keys=frozenset(desc_keys),
            children=tuple(built_children),
        )
        by_key[k] = node
        return node

    roots = tuple(_build(rk, 0, (), ()) for rk in root_keys)

    flattened: list[CategoryTreeNode] = []

    def _collect_preorder(node: CategoryTreeNode) -> None:
        flattened.append(node)
        for ch in node.children:
            _collect_preorder(ch)

    for root in roots:
        _collect_preorder(root)

    return roots, tuple(flattened), by_key


def get_category_subtree_keys(
    raw_expense_type: str,
    nodes_by_key: dict[str, CategoryTreeNode],
) -> set[str]:
    """Return normalized key for `raw_expense_type` plus all its descendant category keys."""
    key = normalize_category_key(raw_expense_type)
    if not key:
        return set()
    node = nodes_by_key.get(key)
    if node is None:
        return {key}
    return {key} | set(node.descendant_keys)


@dataclass(frozen=True)
class CategoryGroupEditorRow:
    """Single row for the UI Customize Nested Category Groups editor."""

    expense_type: str
    norm_key: str
    default_bucket: EligibilityStatus
    current_parent: str  # '' means Independent (top-level)
    default_parent: str  # '' means Independent (top-level)
    is_custom_override: bool


def build_category_group_editor_data(
    expense_types: list[str],
    group_overrides: dict[str, str] | None = None,
) -> tuple[tuple[CategoryGroupEditorRow, ...], tuple[str, ...]]:
    """Build sorted editor rows and available parent-group choices for legacy callers."""
    norm_overrides = (
        {normalize_category_key(k): " ".join(v.strip().split()) for k, v in group_overrides.items()}
        if group_overrides
        else {}
    )
    seen_keys: dict[str, str] = {}
    for raw in expense_types:
        cleaned = " ".join(raw.strip().split())
        if not cleaned:
            continue
        k = normalize_category_key(cleaned)
        if k not in seen_keys:
            seen_keys[k] = cleaned

    parent_choices: set[str] = set(BUILTIN_PARENT_GROUPS) | set(seen_keys.values())
    rows: list[CategoryGroupEditorRow] = []
    for k, label in seen_keys.items():
        def_parent = default_parent_for_category(label)
        if k in norm_overrides:
            cur_parent = norm_overrides[k]
            is_custom = cur_parent.lower() != def_parent.lower()
        else:
            cur_parent = def_parent
            is_custom = False
        if cur_parent:
            parent_choices.add(cur_parent)
        rows.append(
            CategoryGroupEditorRow(
                expense_type=label,
                norm_key=k,
                default_bucket=default_bucket_for_category(label),
                current_parent=cur_parent,
                default_parent=def_parent,
                is_custom_override=is_custom,
            )
        )

    rows.sort(
        key=lambda r: (
            ELIGIBILITY_ORDER[r.default_bucket],
            (r.current_parent or r.expense_type).lower(),
            r.expense_type.lower(),
        )
    )
    return tuple(rows), tuple(sorted(parent_choices, key=str.lower))
