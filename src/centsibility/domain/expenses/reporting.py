"""Annual expense summaries, reconciliation, YoY comparison, and nested category tree reports."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Protocol

from centsibility.domain.expenses.categories import resolve_ancestor_chain
from centsibility.domain.expenses.models import (
    AnnualReconciliationItem,
    BankTransaction,
    EligibilityStatus,
    ExpenseCategoryConfig,
    ReconciliationSourceMode,
)
from centsibility.domain.expenses.taxonomy import (
    ELIGIBILITY_ORDER,
    TYPE_SECTION_LABELS,
    default_bucket_for_category,
    display_category,
    normalize_category_key,
    resolve_nested_scope,
    slugify_dom_id,
)
from centsibility.money import TWELVE, ZERO, quantize_cents


@dataclass(frozen=True)
class CategoryAggregateRow:
    """Annual & Monthly rollup for a single `(eligible_expense, expense_type)` pair."""

    eligible_expense: EligibilityStatus
    expense_type: str
    raw_expense_type: str
    tx_count: int
    gross_withdrawals_usd: Decimal
    refund_offsets_usd: Decimal
    net_annual_usd: Decimal
    monthly_usd: Decimal


@dataclass(frozen=True)
class EligibilitySubtotal:
    """Summary bucket for Fixed / Discretionary / Confirmed / Maybe / UpperBound / etc."""

    key: str
    label: str
    tx_count: int
    gross_withdrawals_usd: Decimal
    refund_offsets_usd: Decimal
    net_annual_usd: Decimal
    monthly_usd: Decimal


@dataclass(frozen=True)
class DepositAggregateRow:
    """Annual & Monthly rollup for non-refund cash inflows by `(eligible_deposit, deposit_type)`."""

    eligible_deposit: str
    deposit_type: str
    tx_count: int
    annual_usd: Decimal
    monthly_usd: Decimal


@dataclass(frozen=True)
class AnnualExpenseSummary:
    """Complete `[YYYY] Aggregate Expenses` view-model for a single tax year."""

    tax_year: int
    tx_count: int
    months_covered: int
    is_partial_year: bool
    min_date: date | None
    max_date: date | None
    category_rows: tuple[CategoryAggregateRow, ...]
    by_eligibility: dict[str, EligibilitySubtotal]
    deposit_rows: tuple[DepositAggregateRow, ...]
    total_deposits_annual_usd: Decimal
    total_refund_offsets_usd: Decimal
    unreviewed_withdrawal_count: int


@dataclass(frozen=True)
class ResolvedReconciliationRow:
    """Single big-ticket breakdown or credit-card bucket resolved for the target year."""

    item: AnnualReconciliationItem
    resolved_annual_usd: Decimal
    monthly_usd: Decimal


@dataclass(frozen=True)
class ReconciliationReport:
    """Compares total Eligible Expenses against big-ticket buckets to expose residual Difference."""

    tax_year: int
    include_maybe: bool
    target_label: str
    target_eligible_annual_usd: Decimal
    target_eligible_monthly_usd: Decimal
    rows: tuple[ResolvedReconciliationRow, ...]
    itemized_subtotal_annual_usd: Decimal
    itemized_subtotal_monthly_usd: Decimal
    residual_difference_annual_usd: Decimal
    residual_difference_monthly_usd: Decimal


def compute_annual_expense_summary(
    txs: list[BankTransaction],
    *,
    tax_year: int,
) -> AnnualExpenseSummary:
    """Compute exact-Decimal Annual & Monthly rollups for `tax_year` (excluding split parents)."""
    year_txs = [tx for tx in txs if not tx.is_split_parent and tx.tax_year == tax_year]

    months: set[int] = set()
    min_dt: date | None = None
    max_dt: date | None = None
    unreviewed_wdr = 0

    # First pass: collect withdrawals by (eligible_expense, raw_expense_type)
    wdr_gross: dict[tuple[EligibilityStatus, str], Decimal] = {}
    wdr_refund: dict[tuple[EligibilityStatus, str], Decimal] = {}
    wdr_count: dict[tuple[EligibilityStatus, str], int] = {}
    fixed_categories: set[str] = set()
    disc_categories: set[str] = set()

    refund_txs: list[BankTransaction] = []
    dep_totals: dict[tuple[str, str], Decimal] = {}
    dep_counts: dict[tuple[str, str], int] = {}
    total_deposits = ZERO
    total_refunds = ZERO

    for tx in year_txs:
        months.add(tx.tx_date.month)
        if min_dt is None or tx.tx_date < min_dt:
            min_dt = tx.tx_date
        if max_dt is None or tx.tx_date > max_dt:
            max_dt = tx.tx_date

        raw_cat = tx.expense_type.strip()
        if tx.withdrawals_usd > ZERO:
            key = (tx.eligible_expense, raw_cat)
            wdr_gross[key] = quantize_cents(wdr_gross.get(key, ZERO) + tx.withdrawals_usd)
            wdr_count[key] = wdr_count.get(key, 0) + 1
            if tx.eligible_expense is EligibilityStatus.FIXED and raw_cat:
                fixed_categories.add(raw_cat.lower())
            elif tx.eligible_expense is EligibilityStatus.DISCRETIONARY and raw_cat:
                disc_categories.add(raw_cat.lower())
            if tx.eligible_expense is EligibilityStatus.UNREVIEWED:
                unreviewed_wdr += 1

        if tx.deposits_usd > ZERO:
            if tx.is_refund_offset:
                refund_txs.append(tx)
            else:
                elig_dep = tx.eligible_deposit.value or "Unlabeled"
                dep_type = tx.deposit_type.strip() or "(Uncategorized)"
                dkey = (elig_dep, dep_type)
                dep_totals[dkey] = quantize_cents(dep_totals.get(dkey, ZERO) + tx.deposits_usd)
                dep_counts[dkey] = dep_counts.get(dkey, 0) + 1
                total_deposits = quantize_cents(total_deposits + tx.deposits_usd)

    # Second pass: net refund offsets against matching (spend_bucket, expense_type)
    for tx in refund_txs:
        raw_cat = tx.expense_type.strip()
        elig = tx.eligible_expense
        if elig is EligibilityStatus.UNREVIEWED and raw_cat:
            cat_l = raw_cat.lower()
            if cat_l in fixed_categories:
                elig = EligibilityStatus.FIXED
            elif cat_l in disc_categories:
                elig = EligibilityStatus.DISCRETIONARY
            elif cat_l not in {"cc payment", "transfer", "income tax"}:
                elig = default_bucket_for_category(raw_cat)
        key = (elig, raw_cat)
        wdr_refund[key] = quantize_cents(wdr_refund.get(key, ZERO) + tx.deposits_usd)
        wdr_count[key] = wdr_count.get(key, 0) + 1
        total_refunds = quantize_cents(total_refunds + tx.deposits_usd)

    all_keys = set(wdr_gross.keys()) | set(wdr_refund.keys())
    cat_rows: list[CategoryAggregateRow] = []
    for elig, raw_cat in all_keys:
        gross = wdr_gross.get((elig, raw_cat), ZERO)
        refund = wdr_refund.get((elig, raw_cat), ZERO)
        net = quantize_cents(gross - refund)
        cat_rows.append(
            CategoryAggregateRow(
                eligible_expense=elig,
                expense_type=display_category(raw_cat),
                raw_expense_type=raw_cat,
                tx_count=wdr_count.get((elig, raw_cat), 0),
                gross_withdrawals_usd=gross,
                refund_offsets_usd=refund,
                net_annual_usd=net,
                monthly_usd=quantize_cents(net / TWELVE),
            )
        )

    cat_rows.sort(
        key=lambda r: (
            ELIGIBILITY_ORDER[r.eligible_expense],
            -r.net_annual_usd,
            r.expense_type.lower(),
        )
    )

    def _subtotal(key: str, label: str, statuses: set[EligibilityStatus]) -> EligibilitySubtotal:
        matching = [r for r in cat_rows if r.eligible_expense in statuses]
        gross = quantize_cents(sum((r.gross_withdrawals_usd for r in matching), ZERO))
        refund = quantize_cents(sum((r.refund_offsets_usd for r in matching), ZERO))
        net = quantize_cents(gross - refund)
        return EligibilitySubtotal(
            key=key,
            label=label,
            tx_count=sum(r.tx_count for r in matching),
            gross_withdrawals_usd=gross,
            refund_offsets_usd=refund,
            net_annual_usd=net,
            monthly_usd=quantize_cents(net / TWELVE),
        )

    by_elig = {
        "Fixed": _subtotal("Fixed", "Fixed (Essential Floor)", {EligibilityStatus.FIXED}),
        "Discretionary": _subtotal(
            "Discretionary", "Flexible", {EligibilityStatus.DISCRETIONARY}
        ),
        "Confirmed": _subtotal(
            "Confirmed",
            "Total Spend (Fixed + Flexible)",
            {EligibilityStatus.FIXED, EligibilityStatus.DISCRETIONARY},
        ),
        "Maybe": _subtotal("Maybe", "Maybe", {EligibilityStatus.MAYBE}),
        "UpperBound": _subtotal(
            "UpperBound",
            "Max Spend (Fixed + Flexible + Maybe)",
            {EligibilityStatus.FIXED, EligibilityStatus.DISCRETIONARY, EligibilityStatus.MAYBE},
        ),
        "Unreviewed": _subtotal("Unreviewed", "Needs Review", {EligibilityStatus.UNREVIEWED}),
        "Excluded": _subtotal(
            "Excluded", "Excluded (Transfers / Tax / CC Payments)", {EligibilityStatus.EXCLUDED}
        ),
    }

    deposit_rows = tuple(
        DepositAggregateRow(
            eligible_deposit=elig_dep,
            deposit_type=dep_type,
            tx_count=dep_counts[(elig_dep, dep_type)],
            annual_usd=amt,
            monthly_usd=quantize_cents(amt / TWELVE),
        )
        for (elig_dep, dep_type), amt in sorted(
            dep_totals.items(), key=lambda kv: (kv[0][0], -kv[1], kv[0][1].lower())
        )
    )

    months_covered = len(months)
    return AnnualExpenseSummary(
        tax_year=tax_year,
        tx_count=len(year_txs),
        months_covered=months_covered,
        is_partial_year=0 < months_covered < 12,
        min_date=min_dt,
        max_date=max_dt,
        category_rows=tuple(cat_rows),
        by_eligibility=by_elig,
        deposit_rows=deposit_rows,
        total_deposits_annual_usd=total_deposits,
        total_refund_offsets_usd=total_refunds,
        unreviewed_withdrawal_count=unreviewed_wdr,
    )


def compute_reconciliation_report(
    summary: AnnualExpenseSummary,
    items: list[AnnualReconciliationItem],
    *,
    include_maybe: bool = False,
) -> ReconciliationReport:
    """Compare total Confirmed (or Upper Bound) Spending against buckets to show Difference."""
    target_key = "UpperBound" if include_maybe else "Confirmed"
    target_sub = summary.by_eligibility[target_key]
    allowed_statuses = (
        {EligibilityStatus.FIXED, EligibilityStatus.DISCRETIONARY, EligibilityStatus.MAYBE}
        if include_maybe
        else {EligibilityStatus.FIXED, EligibilityStatus.DISCRETIONARY}
    )

    # Sum category net annuals across allowed spend buckets for linked items
    net_by_cat: dict[str, Decimal] = {}
    for row in summary.category_rows:
        if row.eligible_expense in allowed_statuses:
            k = row.raw_expense_type.strip().lower()
            net_by_cat[k] = quantize_cents(net_by_cat.get(k, ZERO) + row.net_annual_usd)

    resolved_rows: list[ResolvedReconciliationRow] = []
    subtotal = ZERO
    for item in items:
        if (
            item.source_mode is ReconciliationSourceMode.LINKED_EXPENSE_TYPE
            and item.linked_expense_type
        ):
            amt = net_by_cat.get(item.linked_expense_type.strip().lower(), ZERO)
        else:
            amt = quantize_cents(item.annual_amount_usd)
        subtotal = quantize_cents(subtotal + amt)
        resolved_rows.append(
            ResolvedReconciliationRow(
                item=item,
                resolved_annual_usd=amt,
                monthly_usd=quantize_cents(amt / TWELVE),
            )
        )

    diff = quantize_cents(target_sub.net_annual_usd - subtotal)
    return ReconciliationReport(
        tax_year=summary.tax_year,
        include_maybe=include_maybe,
        target_label=(
            "Fixed + Discretionary + Maybe" if include_maybe else "Fixed + Discretionary"
        ),
        target_eligible_annual_usd=target_sub.net_annual_usd,
        target_eligible_monthly_usd=target_sub.monthly_usd,
        rows=tuple(resolved_rows),
        itemized_subtotal_annual_usd=subtotal,
        itemized_subtotal_monthly_usd=quantize_cents(subtotal / TWELVE),
        residual_difference_annual_usd=diff,
        residual_difference_monthly_usd=quantize_cents(diff / TWELVE),
    )


@dataclass(frozen=True)
class YoyYearCell:
    """Single year's cell in the YoY comparison matrix."""

    annual_usd: Decimal
    monthly_usd: Decimal
    is_partial: bool
    months_covered: int


@dataclass(frozen=True)
class YoySummaryRow:
    """Side-by-side YoY totals row for an eligibility bucket."""

    key: str
    label: str
    cells: dict[int, YoyYearCell]
    avg_annual_usd: Decimal
    avg_monthly_usd: Decimal
    yoy_delta_pct: Decimal | None


@dataclass(frozen=True)
class YoyCategoryRow:
    """Side-by-side YoY matrix row for a single `(eligible_expense, expense_type)`."""

    eligible_expense: EligibilityStatus
    expense_type: str
    raw_expense_type: str
    cells: dict[int, YoyYearCell]
    avg_annual_usd: Decimal
    avg_monthly_usd: Decimal
    yoy_delta_pct: Decimal | None


@dataclass(frozen=True)
class YoyDepositRow:
    """Side-by-side YoY matrix row for a deposit type."""

    deposit_type: str
    cells: dict[int, YoyYearCell]
    avg_annual_usd: Decimal
    avg_monthly_usd: Decimal


@dataclass(frozen=True)
class YoyComparisonReport:
    """Complete `[YoY] Aggregate Expenses` side-by-side comparison across selected years."""

    years: tuple[int, ...]
    annualize_partial: bool
    months_by_year: dict[int, int]
    summary_rows: tuple[YoySummaryRow, ...]
    category_rows: tuple[YoyCategoryRow, ...]
    deposit_rows: tuple[YoyDepositRow, ...]


def _make_yoy_cell(
    raw_annual: Decimal,
    *,
    months_covered: int,
    annualize_partial: bool,
) -> YoyYearCell:
    is_partial = 0 < months_covered < 12
    if annualize_partial and is_partial:
        eff_annual = quantize_cents(raw_annual * TWELVE / Decimal(months_covered))
    else:
        eff_annual = quantize_cents(raw_annual)
    return YoyYearCell(
        annual_usd=eff_annual,
        monthly_usd=quantize_cents(eff_annual / TWELVE),
        is_partial=is_partial,
        months_covered=months_covered,
    )


def _compute_yoy_delta(years: tuple[int, ...], cells: dict[int, YoyYearCell]) -> Decimal | None:
    """Return fractional YoY change `(latest - prior) / prior` (e.g. 0.05 = +5%) if computable."""
    if len(years) < 2:
        return None
    prior_val = cells[years[-2]].annual_usd
    latest_val = cells[years[-1]].annual_usd
    if prior_val <= ZERO:
        return None
    return ((latest_val - prior_val) / prior_val).quantize(Decimal("0.0001"))


def compute_yoy_comparison(
    txs: list[BankTransaction],
    *,
    years: list[int] | None = None,
    annualize_partial: bool = False,
) -> YoyComparisonReport:
    """Build side-by-side multi-year YoY comparison across `years` (ascending)."""
    txs_by_year: dict[int, list[BankTransaction]] = {}
    for tx in txs:
        if not tx.is_split_parent:
            txs_by_year.setdefault(tx.tax_year, []).append(tx)

    selected_years = (
        tuple(sorted(set(years))) if years is not None else tuple(sorted(txs_by_year.keys()))
    )
    if not selected_years:
        return YoyComparisonReport(
            years=(),
            annualize_partial=annualize_partial,
            months_by_year={},
            summary_rows=(),
            category_rows=(),
            deposit_rows=(),
        )

    summaries = {
        yr: compute_annual_expense_summary(txs_by_year.get(yr, []), tax_year=yr)
        for yr in selected_years
    }
    months_by_year = {yr: summaries[yr].months_covered for yr in selected_years}
    n_years = Decimal(len(selected_years))

    # Spend bucket summary rows
    summary_specs = (
        ("Fixed", "Fixed (Essential Floor)"),
        ("Discretionary", "Discretionary (Flexible)"),
        ("Confirmed", "Total Confirmed (Fixed + Discretionary)"),
        ("Maybe", "Maybe (Discretionary)"),
        ("UpperBound", "Upper Bound (Fixed + Discretionary + Maybe)"),
        ("Unreviewed", "Unreviewed"),
        ("Excluded", "Excluded (Transfers / Tax / CC Payments)"),
    )
    summary_rows: list[YoySummaryRow] = []
    for key, label in summary_specs:
        cells = {
            yr: _make_yoy_cell(
                summaries[yr].by_eligibility[key].net_annual_usd,
                months_covered=months_by_year[yr],
                annualize_partial=annualize_partial,
            )
            for yr in selected_years
        }
        avg_ann = quantize_cents(sum((c.annual_usd for c in cells.values()), ZERO) / n_years)
        summary_rows.append(
            YoySummaryRow(
                key=key,
                label=label,
                cells=cells,
                avg_annual_usd=avg_ann,
                avg_monthly_usd=quantize_cents(avg_ann / TWELVE),
                yoy_delta_pct=_compute_yoy_delta(selected_years, cells),
            )
        )

    # Category-by-category matrix across all years
    cat_lookup: dict[tuple[EligibilityStatus, str], dict[int, Decimal]] = {}
    for yr in selected_years:
        for row in summaries[yr].category_rows:
            cat_lookup.setdefault((row.eligible_expense, row.raw_expense_type), {})[yr] = (
                row.net_annual_usd
            )

    cat_rows: list[YoyCategoryRow] = []
    for (elig, raw_cat), yr_map in cat_lookup.items():
        cells = {
            yr: _make_yoy_cell(
                yr_map.get(yr, ZERO),
                months_covered=months_by_year[yr],
                annualize_partial=annualize_partial,
            )
            for yr in selected_years
        }
        avg_ann = quantize_cents(sum((c.annual_usd for c in cells.values()), ZERO) / n_years)
        cat_rows.append(
            YoyCategoryRow(
                eligible_expense=elig,
                expense_type=display_category(raw_cat),
                raw_expense_type=raw_cat,
                cells=cells,
                avg_annual_usd=avg_ann,
                avg_monthly_usd=quantize_cents(avg_ann / TWELVE),
                yoy_delta_pct=_compute_yoy_delta(selected_years, cells),
            )
        )
    cat_rows.sort(
        key=lambda r: (
            ELIGIBILITY_ORDER[r.eligible_expense],
            -r.avg_annual_usd,
            r.expense_type.lower(),
        )
    )

    # Deposits YoY matrix
    dep_lookup: dict[str, dict[int, Decimal]] = {}
    for yr in selected_years:
        for drow in summaries[yr].deposit_rows:
            dep_lookup.setdefault(drow.deposit_type, {})[yr] = quantize_cents(
                dep_lookup.get(drow.deposit_type, {}).get(yr, ZERO) + drow.annual_usd
            )
    dep_rows: list[YoyDepositRow] = []
    for dep_type, yr_map in dep_lookup.items():
        cells = {
            yr: _make_yoy_cell(
                yr_map.get(yr, ZERO),
                months_covered=months_by_year[yr],
                annualize_partial=annualize_partial,
            )
            for yr in selected_years
        }
        avg_ann = quantize_cents(sum((c.annual_usd for c in cells.values()), ZERO) / n_years)
        dep_rows.append(
            YoyDepositRow(
                deposit_type=dep_type,
                cells=cells,
                avg_annual_usd=avg_ann,
                avg_monthly_usd=quantize_cents(avg_ann / TWELVE),
            )
        )
    dep_rows.sort(key=lambda r: (-r.avg_annual_usd, r.deposit_type.lower()))

    return YoyComparisonReport(
        years=selected_years,
        annualize_partial=annualize_partial,
        months_by_year=months_by_year,
        summary_rows=tuple(summary_rows),
        category_rows=tuple(cat_rows),
        deposit_rows=tuple(dep_rows),
    )


# ---------------------------------------------------------------------------
# Shared Generic Nested Category Trie Engine (Annual + YoY Reports)
# ---------------------------------------------------------------------------


def _share_pct(part: Decimal, whole: Decimal) -> Decimal | None:
    if whole <= ZERO:
        return None
    return (part / whole).quantize(Decimal("0.0001"))


class _CategoryRowLike(Protocol):
    @property
    def raw_expense_type(self) -> str: ...

    @property
    def expense_type(self) -> str: ...


class _NestedGroupLike[G](Protocol):
    @property
    def subgroups(self) -> tuple[G, ...]: ...


@dataclass
class _CategoryTrieNode[R]:
    key: str
    label: str
    direct_rows: list[R] = field(default_factory=list)
    child_nodes: dict[str, _CategoryTrieNode[R]] = field(default_factory=dict)


def _insert_rows_into_trie[R: _CategoryRowLike](
    rows: Iterable[R],
    *,
    category_configs: dict[str, ExpenseCategoryConfig] | None,
    norm_overrides: dict[str, str] | None,
) -> dict[str, _CategoryTrieNode[R]]:
    root_trie: dict[str, _CategoryTrieNode[R]] = {}
    for row in rows:
        chain = resolve_ancestor_chain(
            row.raw_expense_type,
            category_configs=category_configs,
            group_overrides=norm_overrides,
        )
        cur_map = root_trie
        node_ref: _CategoryTrieNode[R] | None = None
        for k, lbl in chain:
            if k not in cur_map:
                cur_map[k] = _CategoryTrieNode(key=k, label=lbl)
            node_ref = cur_map[k]
            cur_map = node_ref.child_nodes
        assert node_ref is not None
        node_ref.direct_rows.append(row)
    return root_trie


def _flatten_nested_groups[G: _NestedGroupLike](groups: Iterable[G]) -> tuple[G, ...]:
    out: list[G] = []

    def _walk(node: G) -> None:
        out.append(node)
        for sg in node.subgroups:
            _walk(sg)

    for g in groups:
        _walk(g)
    return tuple(out)


def _build_nested_groups_from_trie[R: _CategoryRowLike, G](
    root_trie: dict[str, _CategoryTrieNode[R]],
    *,
    id_prefix: str,
    elig: EligibilityStatus,
    make_leaf: Callable[
        [str, str, R, int, tuple[str, ...], tuple[str, ...], bool],
        G,
    ],
    make_parent: Callable[
        [str, _CategoryTrieNode[R], list[G], int, tuple[str, ...], tuple[str, ...]],
        G,
    ],
    sort_key: Callable[[G], Any],
) -> list[G]:
    """Recursively materialize a category trie into sorted nested report group nodes."""
    counter = [0]
    elig_slug = elig.value.lower()

    def _walk(
        tnode: _CategoryTrieNode[R],
        depth: int,
        parent_path: tuple[str, ...],
        ancestor_ids: tuple[str, ...],
    ) -> G:
        gid = slugify_dom_id(f"{id_prefix}-{elig_slug}-{counter[0]}", tnode.label)
        counter[0] += 1
        my_path = parent_path + (tnode.label,)

        if not tnode.child_nodes and len(tnode.direct_rows) == 1:
            dr = tnode.direct_rows[0]
            label = dr.expense_type if tnode.key == "" else tnode.label
            return make_leaf(gid, label, dr, depth, my_path, ancestor_ids, False)

        child_ancestors = ancestor_ids + (gid,)
        subgroups: list[G] = [
            _walk(cn, depth + 1, my_path, child_ancestors)
            for cn in tnode.child_nodes.values()
        ]
        for dr in tnode.direct_rows:
            leaf_gid = slugify_dom_id(
                f"{id_prefix}-{elig_slug}-{counter[0]}", f"{dr.expense_type}-direct"
            )
            counter[0] += 1
            subgroups.append(
                make_leaf(
                    leaf_gid,
                    dr.expense_type,
                    dr,
                    depth + 1,
                    my_path + (dr.expense_type,),
                    child_ancestors,
                    True,
                )
            )

        subgroups.sort(key=sort_key)
        return make_parent(gid, tnode, subgroups, depth, my_path, ancestor_ids)

    built_groups = [_walk(rn, 0, (), ()) for rn in root_trie.values()]
    built_groups.sort(key=sort_key)
    return built_groups


@dataclass(frozen=True)
class NestedAnnualChildRow:
    """Single leaf expense type row inside a category subtree for one tax year."""

    row: CategoryAggregateRow
    share_of_total_pct: Decimal | None


@dataclass(frozen=True)
class NestedAnnualCategoryGroup:
    """Recursive category tree node within a Spend Type section for a single tax year."""

    group_id: str
    eligible_expense: EligibilityStatus
    parent_group: str
    tx_count: int
    gross_withdrawals_usd: Decimal
    refund_offsets_usd: Decimal
    net_annual_usd: Decimal
    monthly_usd: Decimal
    share_of_total_pct: Decimal | None
    children: tuple[NestedAnnualChildRow, ...]
    has_nested_children: bool
    depth: int = 0
    path: tuple[str, ...] = ()
    raw_expense_type: str = ""
    ancestor_ids: tuple[str, ...] = ()
    is_direct_self: bool = False
    subgroups: tuple[NestedAnnualCategoryGroup, ...] = ()


@dataclass(frozen=True)
class NestedAnnualTypeSection:
    """Level-1 Spend Type section (`Fixed`, `Discretionary`, `Maybe`, etc.) for a single year."""

    eligible_expense: EligibilityStatus
    label: str
    tx_count: int
    gross_withdrawals_usd: Decimal
    refund_offsets_usd: Decimal
    net_annual_usd: Decimal
    monthly_usd: Decimal
    share_of_total_pct: Decimal | None
    groups: tuple[NestedAnnualCategoryGroup, ...]
    flattened_nodes: tuple[NestedAnnualCategoryGroup, ...] = ()


@dataclass(frozen=True)
class NestedAnnualCategoryReport:
    """Arbitrary-depth nested annual report: Spend Type -> Category Tree."""

    tax_year: int
    scope: str
    scope_label: str
    sections: tuple[NestedAnnualTypeSection, ...]
    total_tx_count: int
    total_gross_withdrawals_usd: Decimal
    total_refund_offsets_usd: Decimal
    total_net_annual_usd: Decimal
    total_monthly_usd: Decimal
    group_count: int


def build_nested_annual_report(
    summary: AnnualExpenseSummary,
    *,
    scope: str = "upper_bound",
    group_overrides: dict[str, str] | None = None,
    category_configs: dict[str, ExpenseCategoryConfig] | None = None,
) -> NestedAnnualCategoryReport:
    """Build an arbitrary-depth annual report grouped by Spend Type first, then Category Tree."""
    norm_scope, scope_label, allowed_statuses = resolve_nested_scope(scope)
    norm_overrides = (
        {normalize_category_key(k): v for k, v in group_overrides.items()}
        if group_overrides
        else None
    )

    scoped_rows = [r for r in summary.category_rows if r.eligible_expense in allowed_statuses]
    grand_gross = quantize_cents(sum((r.gross_withdrawals_usd for r in scoped_rows), ZERO))
    grand_refund = quantize_cents(sum((r.refund_offsets_usd for r in scoped_rows), ZERO))
    grand_net = quantize_cents(grand_gross - grand_refund)
    grand_tx = sum(r.tx_count for r in scoped_rows)

    by_type: dict[EligibilityStatus, list[CategoryAggregateRow]] = {}
    for row in scoped_rows:
        by_type.setdefault(row.eligible_expense, []).append(row)

    sections: list[NestedAnnualTypeSection] = []
    total_groups = 0
    for elig in sorted(by_type.keys(), key=lambda e: ELIGIBILITY_ORDER[e]):
        root_trie = _insert_rows_into_trie(
            by_type[elig],
            category_configs=category_configs,
            norm_overrides=norm_overrides,
        )

        def _make_leaf(
            gid: str,
            label: str,
            dr: CategoryAggregateRow,
            depth: int,
            path: tuple[str, ...],
            ancestor_ids: tuple[str, ...],
            is_direct_self: bool,
            *,
            _elig: EligibilityStatus = elig,
        ) -> NestedAnnualCategoryGroup:
            ch = NestedAnnualChildRow(
                row=dr,
                share_of_total_pct=_share_pct(dr.net_annual_usd, grand_net),
            )
            return NestedAnnualCategoryGroup(
                group_id=gid,
                eligible_expense=_elig,
                parent_group=label,
                tx_count=dr.tx_count,
                gross_withdrawals_usd=dr.gross_withdrawals_usd,
                refund_offsets_usd=dr.refund_offsets_usd,
                net_annual_usd=dr.net_annual_usd,
                monthly_usd=dr.monthly_usd,
                share_of_total_pct=_share_pct(dr.net_annual_usd, grand_net),
                children=(ch,),
                has_nested_children=False,
                depth=depth,
                path=path,
                raw_expense_type=dr.raw_expense_type,
                ancestor_ids=ancestor_ids,
                is_direct_self=is_direct_self,
                subgroups=(),
            )

        def _make_parent(
            gid: str,
            tnode: _CategoryTrieNode[CategoryAggregateRow],
            subgroups: list[NestedAnnualCategoryGroup],
            depth: int,
            path: tuple[str, ...],
            ancestor_ids: tuple[str, ...],
            *,
            _elig: EligibilityStatus = elig,
        ) -> NestedAnnualCategoryGroup:
            grp_gross = quantize_cents(sum((g.gross_withdrawals_usd for g in subgroups), ZERO))
            grp_refund = quantize_cents(sum((g.refund_offsets_usd for g in subgroups), ZERO))
            grp_net = quantize_cents(grp_gross - grp_refund)
            grp_tx = sum(g.tx_count for g in subgroups)
            all_leaves = tuple(c for sg in subgroups for c in sg.children)
            return NestedAnnualCategoryGroup(
                group_id=gid,
                eligible_expense=_elig,
                parent_group=tnode.label,
                tx_count=grp_tx,
                gross_withdrawals_usd=grp_gross,
                refund_offsets_usd=grp_refund,
                net_annual_usd=grp_net,
                monthly_usd=quantize_cents(grp_net / TWELVE),
                share_of_total_pct=_share_pct(grp_net, grand_net),
                children=all_leaves,
                has_nested_children=True,
                depth=depth,
                path=path,
                raw_expense_type=tnode.label if tnode.key else "",
                ancestor_ids=ancestor_ids,
                is_direct_self=False,
                subgroups=tuple(subgroups),
            )

        built_groups = _build_nested_groups_from_trie(
            root_trie,
            id_prefix="ann",
            elig=elig,
            make_leaf=_make_leaf,
            make_parent=_make_parent,
            sort_key=lambda g: (-g.net_annual_usd, g.parent_group.lower()),
        )
        sec_gross = quantize_cents(sum((g.gross_withdrawals_usd for g in built_groups), ZERO))
        sec_refund = quantize_cents(sum((g.refund_offsets_usd for g in built_groups), ZERO))
        sec_net = quantize_cents(sec_gross - sec_refund)
        sec_tx = sum(g.tx_count for g in built_groups)
        total_groups += len(built_groups)
        sections.append(
            NestedAnnualTypeSection(
                eligible_expense=elig,
                label=TYPE_SECTION_LABELS[elig],
                tx_count=sec_tx,
                gross_withdrawals_usd=sec_gross,
                refund_offsets_usd=sec_refund,
                net_annual_usd=sec_net,
                monthly_usd=quantize_cents(sec_net / TWELVE),
                share_of_total_pct=_share_pct(sec_net, grand_net),
                groups=tuple(built_groups),
                flattened_nodes=_flatten_nested_groups(built_groups),
            )
        )

    return NestedAnnualCategoryReport(
        tax_year=summary.tax_year,
        scope=norm_scope,
        scope_label=scope_label,
        sections=tuple(sections),
        total_tx_count=grand_tx,
        total_gross_withdrawals_usd=grand_gross,
        total_refund_offsets_usd=grand_refund,
        total_net_annual_usd=grand_net,
        total_monthly_usd=quantize_cents(grand_net / TWELVE),
        group_count=total_groups,
    )


@dataclass(frozen=True)
class NestedYoyCategoryGroup:
    """Recursive category tree node within a Spend Type section across multiple years."""

    group_id: str
    eligible_expense: EligibilityStatus
    parent_group: str
    cells: dict[int, YoyYearCell]
    avg_annual_usd: Decimal
    avg_monthly_usd: Decimal
    yoy_delta_pct: Decimal | None
    children: tuple[YoyCategoryRow, ...]
    has_nested_children: bool
    depth: int = 0
    path: tuple[str, ...] = ()
    raw_expense_type: str = ""
    ancestor_ids: tuple[str, ...] = ()
    is_direct_self: bool = False
    subgroups: tuple[NestedYoyCategoryGroup, ...] = ()


@dataclass(frozen=True)
class NestedYoyTypeSection:
    """Level-1 Spend Type section for multi-year YoY comparison."""

    eligible_expense: EligibilityStatus
    label: str
    cells: dict[int, YoyYearCell]
    avg_annual_usd: Decimal
    avg_monthly_usd: Decimal
    yoy_delta_pct: Decimal | None
    groups: tuple[NestedYoyCategoryGroup, ...]
    flattened_nodes: tuple[NestedYoyCategoryGroup, ...] = ()


@dataclass(frozen=True)
class NestedYoyCategoryReport:
    """Arbitrary-depth nested YoY report: Spend Type -> Category Tree."""

    years: tuple[int, ...]
    annualize_partial: bool
    months_by_year: dict[int, int]
    scope: str
    scope_label: str
    sections: tuple[NestedYoyTypeSection, ...]
    total_cells: dict[int, YoyYearCell]
    total_avg_annual_usd: Decimal
    total_avg_monthly_usd: Decimal
    total_yoy_delta_pct: Decimal | None
    group_count: int


def _sum_yoy_cells(
    years: tuple[int, ...],
    months_by_year: dict[int, int],
    cell_maps: list[dict[int, YoyYearCell]],
) -> tuple[dict[int, YoyYearCell], Decimal, Decimal, Decimal | None]:
    """Sum exact-Decimal `YoyYearCell` dicts across child rows so parents reconcile to the cent."""
    n_years = Decimal(len(years)) if years else Decimal(1)
    combined: dict[int, YoyYearCell] = {}
    for yr in years:
        ann = quantize_cents(sum((cm[yr].annual_usd for cm in cell_maps), ZERO))
        mc = months_by_year.get(yr, 12)
        combined[yr] = YoyYearCell(
            annual_usd=ann,
            monthly_usd=quantize_cents(ann / TWELVE),
            is_partial=0 < mc < 12,
            months_covered=mc,
        )
    avg_ann = quantize_cents(sum((c.annual_usd for c in combined.values()), ZERO) / n_years)
    avg_mo = quantize_cents(avg_ann / TWELVE)
    delta = _compute_yoy_delta(years, combined)
    return combined, avg_ann, avg_mo, delta


YOY_SORT_CHOICES: tuple[tuple[str, str], ...] = (
    ("latest_year", "Latest Year ($ High → Low)"),
    ("avg_annual", "Multi-Year Avg ($ High → Low)"),
    ("yoy_delta", "Biggest YoY Increase (%)"),
    ("alpha", "Alphabetical (A → Z)"),
)


def build_nested_yoy_report(
    report: YoyComparisonReport,
    *,
    scope: str = "upper_bound",
    group_overrides: dict[str, str] | None = None,
    category_configs: dict[str, ExpenseCategoryConfig] | None = None,
    sort_by: str = "latest_year",
) -> NestedYoyCategoryReport:
    """Build an arbitrary-depth YoY report grouped by Spend Type first, then Category Tree."""
    norm_scope, scope_label, allowed_statuses = resolve_nested_scope(scope)
    norm_overrides = (
        {normalize_category_key(k): v for k, v in group_overrides.items()}
        if group_overrides
        else None
    )
    years = report.years
    months_by_year = report.months_by_year

    if not years:
        return NestedYoyCategoryReport(
            years=(),
            annualize_partial=report.annualize_partial,
            months_by_year={},
            scope=norm_scope,
            scope_label=scope_label,
            sections=(),
            total_cells={},
            total_avg_annual_usd=ZERO,
            total_avg_monthly_usd=ZERO,
            total_yoy_delta_pct=None,
            group_count=0,
        )

    scoped_rows = [r for r in report.category_rows if r.eligible_expense in allowed_statuses]
    by_type: dict[EligibilityStatus, list[YoyCategoryRow]] = {}
    for row in scoped_rows:
        by_type.setdefault(row.eligible_expense, []).append(row)

    latest_yr = years[-1]

    def _yoy_sort_key(g: NestedYoyCategoryGroup) -> tuple[object, ...]:
        latest_amt = g.cells[latest_yr].annual_usd if latest_yr in g.cells else ZERO
        if sort_by == "avg_annual":
            return (-g.avg_annual_usd, g.parent_group.lower())
        if sort_by == "yoy_delta":
            has_delta = g.yoy_delta_pct is not None
            return (
                0 if has_delta else 1,
                -(g.yoy_delta_pct if g.yoy_delta_pct is not None else ZERO),
                -latest_amt,
                g.parent_group.lower(),
            )
        if sort_by == "alpha":
            return (g.parent_group.lower(),)
        return (-latest_amt, -g.avg_annual_usd, g.parent_group.lower())

    sections: list[NestedYoyTypeSection] = []
    total_groups = 0
    for elig in sorted(by_type.keys(), key=lambda e: ELIGIBILITY_ORDER[e]):
        root_trie = _insert_rows_into_trie(
            by_type[elig],
            category_configs=category_configs,
            norm_overrides=norm_overrides,
        )

        def _make_leaf(
            gid: str,
            label: str,
            dr: YoyCategoryRow,
            depth: int,
            path: tuple[str, ...],
            ancestor_ids: tuple[str, ...],
            is_direct_self: bool,
            *,
            _elig: EligibilityStatus = elig,
        ) -> NestedYoyCategoryGroup:
            return NestedYoyCategoryGroup(
                group_id=gid,
                eligible_expense=_elig,
                parent_group=label,
                cells=dr.cells,
                avg_annual_usd=dr.avg_annual_usd,
                avg_monthly_usd=dr.avg_monthly_usd,
                yoy_delta_pct=dr.yoy_delta_pct,
                children=(dr,),
                has_nested_children=False,
                depth=depth,
                path=path,
                raw_expense_type=dr.raw_expense_type,
                ancestor_ids=ancestor_ids,
                is_direct_self=is_direct_self,
                subgroups=(),
            )

        def _make_parent(
            gid: str,
            tnode: _CategoryTrieNode[YoyCategoryRow],
            subgroups: list[NestedYoyCategoryGroup],
            depth: int,
            path: tuple[str, ...],
            ancestor_ids: tuple[str, ...],
            *,
            _elig: EligibilityStatus = elig,
        ) -> NestedYoyCategoryGroup:
            grp_cells, grp_avg_ann, grp_avg_mo, grp_delta = _sum_yoy_cells(
                years, months_by_year, [g.cells for g in subgroups]
            )
            all_leaves = tuple(c for sg in subgroups for c in sg.children)
            return NestedYoyCategoryGroup(
                group_id=gid,
                eligible_expense=_elig,
                parent_group=tnode.label,
                cells=grp_cells,
                avg_annual_usd=grp_avg_ann,
                avg_monthly_usd=grp_avg_mo,
                yoy_delta_pct=grp_delta,
                children=all_leaves,
                has_nested_children=True,
                depth=depth,
                path=path,
                raw_expense_type=tnode.label if tnode.key else "",
                ancestor_ids=ancestor_ids,
                is_direct_self=False,
                subgroups=tuple(subgroups),
            )

        built_groups = _build_nested_groups_from_trie(
            root_trie,
            id_prefix="yoy",
            elig=elig,
            make_leaf=_make_leaf,
            make_parent=_make_parent,
            sort_key=_yoy_sort_key,
        )
        sec_cells, sec_avg_ann, sec_avg_mo, sec_delta = _sum_yoy_cells(
            years, months_by_year, [g.cells for g in built_groups]
        )
        total_groups += len(built_groups)
        sections.append(
            NestedYoyTypeSection(
                eligible_expense=elig,
                label=TYPE_SECTION_LABELS[elig],
                cells=sec_cells,
                avg_annual_usd=sec_avg_ann,
                avg_monthly_usd=sec_avg_mo,
                yoy_delta_pct=sec_delta,
                groups=tuple(built_groups),
                flattened_nodes=_flatten_nested_groups(built_groups),
            )
        )

    tot_cells, tot_avg_ann, tot_avg_mo, tot_delta = _sum_yoy_cells(
        years, months_by_year, [s.cells for s in sections]
    )
    return NestedYoyCategoryReport(
        years=years,
        annualize_partial=report.annualize_partial,
        months_by_year=months_by_year,
        scope=norm_scope,
        scope_label=scope_label,
        sections=tuple(sections),
        total_cells=tot_cells,
        total_avg_annual_usd=tot_avg_ann,
        total_avg_monthly_usd=tot_avg_mo,
        total_yoy_delta_pct=tot_delta,
        group_count=total_groups,
    )
