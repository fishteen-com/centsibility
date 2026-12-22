"""Flex Budget monthly pacing (with optional sinking-fund rollovers) & SVG Sankey cash flow."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from centsibility.domain.expenses.models import (
    BankTransaction,
    EligibilityStatus,
    MonthlyBudgetTarget,
)
from centsibility.domain.expenses.reporting import AnnualExpenseSummary, NestedAnnualCategoryReport
from centsibility.domain.expenses.taxonomy import normalize_category_key
from centsibility.money import HUNDRED, ZERO, quantize_cents

BUCKET_KEY_FIXED = "__fixed__"
BUCKET_KEY_FLEXIBLE = "__flexible__"


@dataclass(frozen=True)
class BudgetPacingRow:
    """Single Flex Budget monthly pacing row with optional YTD sinking-fund rollover."""

    category_key: str
    label: str
    monthly_target_usd: Decimal
    month_actual_usd: Decimal
    remaining_usd: Decimal
    pct_used: Decimal
    bar_width_pct: int
    status_tone: str  # 'ok' | 'warn' | 'over'
    rollover_enabled: bool
    ytd_rollover_balance_usd: Decimal


@dataclass(frozen=True)
class BudgetPacingReport:
    """Flex Budget pacing snapshot for a target `(tax_year, month)`."""

    tax_year: int
    month: int
    month_label: str
    rows: tuple[BudgetPacingRow, ...]
    total_target_usd: Decimal
    total_actual_usd: Decimal


_MONTH_NAMES = (
    "",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)


def compute_budget_pacing(
    txs: list[BankTransaction],
    targets: list[MonthlyBudgetTarget],
    *,
    tax_year: int,
    month: int | None = None,
) -> BudgetPacingReport:
    """Compute monthly actuals vs. targets and YTD rollover balances for `tax_year`."""
    year_txs = [
        tx
        for tx in txs
        if not tx.is_split_parent
        and tx.tax_year == tax_year
        and tx.eligible_expense is not EligibilityStatus.EXCLUDED
    ]
    active_month = month or max((tx.tx_date.month for tx in year_txs), default=1)
    active_month = max(1, min(12, active_month))

    # Aggregate net spend (withdrawals - refund offsets) for active_month and YTD (1..active_month)
    def _match_net(target_key: str, *, up_to_month: bool) -> Decimal:
        total = ZERO
        for tx in year_txs:
            if up_to_month:
                if tx.tx_date.month > active_month:
                    continue
            elif tx.tx_date.month != active_month:
                continue

            matched = False
            if target_key == BUCKET_KEY_FIXED:
                matched = tx.eligible_expense is EligibilityStatus.FIXED
            elif target_key == BUCKET_KEY_FLEXIBLE:
                matched = tx.eligible_expense is EligibilityStatus.DISCRETIONARY
            else:
                matched = normalize_category_key(tx.expense_type) == target_key

            if not matched:
                continue
            if tx.withdrawals_usd > ZERO:
                total = quantize_cents(total + tx.withdrawals_usd)
            elif tx.deposits_usd > ZERO and tx.is_refund_offset:
                total = quantize_cents(total - tx.deposits_usd)
        return max(ZERO, total)

    rows: list[BudgetPacingRow] = []
    for tgt in targets:
        tkey = normalize_category_key(tgt.category_key)
        monthly_tgt = quantize_cents(tgt.monthly_target_usd)
        month_act = _match_net(tkey, up_to_month=False)
        ytd_act = _match_net(tkey, up_to_month=True)
        ytd_budget = quantize_cents(monthly_tgt * Decimal(active_month))
        rollover_bal = quantize_cents(ytd_budget - ytd_act) if tgt.rollover_enabled else ZERO

        effective_budget = (
            quantize_cents(monthly_tgt + max(ZERO, rollover_bal - (monthly_tgt - month_act)))
            if tgt.rollover_enabled
            else monthly_tgt
        )
        rem = quantize_cents(effective_budget - month_act)
        if monthly_tgt > ZERO:
            pct = quantize_cents((month_act / monthly_tgt) * HUNDRED)
            bar_w = min(100, max(0, int(pct)))
        else:
            pct = ZERO
            bar_w = 0

        if pct > Decimal("100.00"):
            tone = "over"
        elif pct >= Decimal("85.00"):
            tone = "warn"
        else:
            tone = "ok"

        rows.append(
            BudgetPacingRow(
                category_key=tkey,
                label=tgt.label,
                monthly_target_usd=monthly_tgt,
                month_actual_usd=month_act,
                remaining_usd=rem,
                pct_used=pct,
                bar_width_pct=bar_w,
                status_tone=tone,
                rollover_enabled=tgt.rollover_enabled,
                ytd_rollover_balance_usd=rollover_bal,
            )
        )

    return BudgetPacingReport(
        tax_year=tax_year,
        month=active_month,
        month_label=f"{_MONTH_NAMES[active_month]} {tax_year}",
        rows=tuple(rows),
        total_target_usd=quantize_cents(sum((r.monthly_target_usd for r in rows), ZERO)),
        total_actual_usd=quantize_cents(sum((r.month_actual_usd for r in rows), ZERO)),
    )


# ---------------------------------------------------------------------------
# CSP-Safe Inline SVG Sankey Cash Flow Diagram (3-column: Inflows -> Buckets -> Top Categories)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SankeyNode:
    label: str
    amount_usd: Decimal
    x: float
    y: float
    width: float
    height: float
    color_class: str
    label_x: float
    label_anchor: str
    href: str | None = None


@dataclass(frozen=True)
class SankeyLink:
    path_d: str
    stroke_width: float
    color_class: str
    title: str


@dataclass(frozen=True)
class SankeyDiagram:
    width: int
    height: int
    nodes: tuple[SankeyNode, ...]
    links: tuple[SankeyLink, ...]


def _cubic_sankey_path(x0: float, y0: float, x1: float, y1: float) -> str:
    mx = (x0 + x1) / 2.0
    return f"M {x0:.1f} {y0:.1f} C {mx:.1f} {y0:.1f}, {mx:.1f} {y1:.1f}, {x1:.1f} {y1:.1f}"


def build_cash_flow_sankey(
    summary: AnnualExpenseSummary,
    nested: NestedAnnualCategoryReport | None = None,
) -> SankeyDiagram | None:
    """Build a 3-column CSP-safe SVG Sankey diagram: Inflows -> Spend Buckets -> Top Categories."""
    fixed_amt = max(ZERO, summary.by_eligibility["Fixed"].net_annual_usd)
    flex_amt = max(ZERO, summary.by_eligibility["Discretionary"].net_annual_usd)
    maybe_amt = max(ZERO, summary.by_eligibility["Maybe"].net_annual_usd)
    total_spend = quantize_cents(fixed_amt + flex_amt + maybe_amt)
    inflows = max(ZERO, summary.total_deposits_annual_usd)
    total_base = max(inflows, total_spend)
    if total_base <= ZERO:
        return None

    net_savings = max(ZERO, quantize_cents(inflows - total_spend))

    W = 760
    pad_top, pad_bot = 20.0, 20.0
    base_scale_h = 210.0
    min_slot_h = 30.0
    gap1 = 12.0
    gap2 = 8.0
    node_w = 14.0
    x_col0, x_col1, x_col2 = 145.0, 370.0, 585.0

    def _scale(amt: Decimal) -> float:
        return max(4.0, float(amt / total_base) * base_scale_h)

    # Column 1 specs: Fixed, Flexible, Maybe, Net Savings
    mid_specs: list[tuple[str, Decimal, str, EligibilityStatus | None]] = []
    if fixed_amt > ZERO:
        mid_specs.append(("Fixed", fixed_amt, "seg-roth", EligibilityStatus.FIXED))
    if flex_amt > ZERO:
        mid_specs.append(("Flexible", flex_amt, "seg-taxable", EligibilityStatus.DISCRETIONARY))
    if maybe_amt > ZERO:
        mid_specs.append(("Maybe", maybe_amt, "seg-home", EligibilityStatus.MAYBE))
    if net_savings > ZERO:
        mid_specs.append(("Net Savings", net_savings, "seg-cash", None))

    mid_statuses = {status for _, _, _, status in mid_specs if status is not None}

    # Column 2 specs: Top 7 Category Groups from nested report (or flat category rows)
    cat_items: list[tuple[str, Decimal, EligibilityStatus, str | None]] = []
    if nested is not None and nested.sections:
        for sec in nested.sections:
            if sec.eligible_expense not in mid_statuses:
                continue
            for grp in sec.groups:
                if grp.net_annual_usd > ZERO:
                    cat_items.append(
                        (
                            grp.parent_group,
                            grp.net_annual_usd,
                            sec.eligible_expense,
                            f"#{grp.group_id}",
                        )
                    )
    else:
        for crow in summary.category_rows:
            if crow.eligible_expense in mid_statuses and crow.net_annual_usd > ZERO:
                cat_items.append(
                    (crow.expense_type, crow.net_annual_usd, crow.eligible_expense, None)
                )

    cat_items.sort(key=lambda item: -item[1])
    top_cats = cat_items[:7]

    # Dynamically size SVG height so two-line node labels never overlap even with 7 small categories
    mid_slots = [max(_scale(a), min_slot_h) for _, a, _, _ in mid_specs]
    total_mid_h = sum(mid_slots) + gap1 * max(0, len(mid_slots) - 1)
    right_slots = [max(_scale(a), min_slot_h) for _, a, _, _ in top_cats]
    total_right_h = sum(right_slots) + gap2 * max(0, len(right_slots) - 1)
    src_label = "Income & Inflows" if inflows > ZERO else "Total Outflows"
    src_amt = inflows if inflows > ZERO else total_spend
    src_h = _scale(src_amt)

    usable_h = max(250.0, src_h, total_mid_h, total_right_h)
    H = int(round(pad_top + usable_h + pad_bot))

    nodes: list[SankeyNode] = []
    links: list[SankeyLink] = []

    # Column 0: Total Inflows (or Total Spend if inflows == 0)
    src_y = pad_top + (usable_h - src_h) / 2.0
    nodes.append(
        SankeyNode(
            label=src_label,
            amount_usd=src_amt,
            x=x_col0,
            y=src_y,
            width=node_w,
            height=src_h,
            color_class="seg-cash",
            label_x=x_col0 - 8.0,
            label_anchor="end",
            href="#cash-inflows" if inflows > ZERO else "#spend-type-summary",
        )
    )

    # Column 1 placement (centered vertically inside each node's non-overlapping slot)
    y_slot = pad_top + (usable_h - total_mid_h) / 2.0
    src_offset = src_y
    mid_positions: dict[EligibilityStatus, tuple[float, float, str]] = {}
    for (label, amt, color_cls, status), slot_h in zip(mid_specs, mid_slots, strict=True):
        nh = _scale(amt)
        bar_y = y_slot + (slot_h - nh) / 2.0
        nodes.append(
            SankeyNode(
                label=label,
                amount_usd=amt,
                x=x_col1,
                y=bar_y,
                width=node_w,
                height=nh,
                color_class=color_cls,
                label_x=x_col1 - 8.0,
                label_anchor="end",
                href=f"#nested-bucket-{status.value.lower()}" if status is not None else None,
            )
        )
        sw = max(2.0, min(nh, src_h * float(amt / total_base)))
        links.append(
            SankeyLink(
                path_d=_cubic_sankey_path(
                    x_col0 + node_w,
                    min(src_y + src_h - sw / 2.0, src_offset + sw / 2.0),
                    x_col1,
                    bar_y + nh / 2.0,
                ),
                stroke_width=sw,
                color_class=color_cls,
                title=f"{src_label} → {label}: ${amt:,.2f}",
            )
        )
        src_offset += sw
        if status is not None:
            mid_positions[status] = (bar_y, nh, color_cls)
        y_slot += slot_h + gap1

    # Column 2 placement (each category gets at least min_slot_h so labels never collide)
    if top_cats:
        ry_slot = pad_top + (usable_h - total_right_h) / 2.0
        mid_running: dict[EligibilityStatus, float] = {k: v[0] for k, v in mid_positions.items()}
        for (cname, camt, cstatus, chref), slot_h in zip(top_cats, right_slots, strict=True):
            nh = _scale(camt)
            bar_y = ry_slot + (slot_h - nh) / 2.0
            mid_y, mid_h, color_cls = mid_positions[cstatus]
            nodes.append(
                SankeyNode(
                    label=cname[:22],
                    amount_usd=camt,
                    x=x_col2,
                    y=bar_y,
                    width=node_w,
                    height=nh,
                    color_class=color_cls,
                    label_x=x_col2 + node_w + 8.0,
                    label_anchor="start",
                    href=chref,
                )
            )
            sw = max(2.0, nh * 0.85)
            my = min(mid_y + mid_h - sw / 2.0, mid_running[cstatus] + sw / 2.0)
            my = max(mid_y + sw / 2.0, my)
            mid_running[cstatus] += sw
            links.append(
                SankeyLink(
                    path_d=_cubic_sankey_path(
                        x_col1 + node_w,
                        my,
                        x_col2,
                        bar_y + nh / 2.0,
                    ),
                    stroke_width=sw,
                    color_class=color_cls,
                    title=f"{cname}: ${camt:,.2f}",
                )
            )
            ry_slot += slot_h + gap2

    return SankeyDiagram(width=W, height=H, nodes=tuple(nodes), links=tuple(links))
