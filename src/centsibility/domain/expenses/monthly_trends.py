"""Monthly spending breakdown and CSP-safe Month-over-Month (MoM) stacked SVG chart builder."""

from __future__ import annotations

import calendar
import json
from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal
from typing import Protocol

from centsibility.domain.expenses.models import BankTransaction, SpendBucket
from centsibility.domain.expenses.taxonomy import normalize_category_key
from centsibility.money import ZERO, quantize_cents

MONTH_NAMES: tuple[str, ...] = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


class CategoryTreeNodeLike(Protocol):
    """Minimal structural protocol for category tree nodes used in MoM filtering."""

    @property
    def key(self) -> str: ...

    @property
    def descendant_keys(self) -> frozenset[str]: ...


def fmt_short_usd(val: Decimal) -> str:
    """Format compact dollar label for chart axes and bar tops (e.g., '$1.2k' or '$420')."""
    if val >= Decimal("1000"):
        return f"${val / Decimal('1000'):.1f}k"
    return f"${val:,.0f}"


def build_monthly_breakdown(
    all_txs: Sequence[BankTransaction],
    selected_year: int,
) -> tuple[list[dict[str, object]], dict[int, Decimal], dict[int, Decimal]]:
    """Aggregate Jan–Dec Fixed, Flexible, Maybe, MoM %, and per-month category drill-downs."""
    m_fixed = {m: ZERO for m in range(1, 13)}
    m_disc = {m: ZERO for m in range(1, 13)}
    m_maybe = {m: ZERO for m in range(1, 13)}
    m_cats: dict[int, dict[tuple[str, str], tuple[Decimal, int]]] = {m: {} for m in range(1, 13)}

    for tx in all_txs:
        m = tx.tx_date.month
        cat_name = tx.expense_type.strip() or "(Uncategorized)"
        elig = tx.eligible_expense
        if tx.withdrawals_usd > ZERO:
            if elig is SpendBucket.FIXED:
                m_fixed[m] = quantize_cents(m_fixed[m] + tx.withdrawals_usd)
            elif elig is SpendBucket.DISCRETIONARY:
                m_disc[m] = quantize_cents(m_disc[m] + tx.withdrawals_usd)
            elif elig is SpendBucket.MAYBE:
                m_maybe[m] = quantize_cents(m_maybe[m] + tx.withdrawals_usd)
            if elig in (SpendBucket.FIXED, SpendBucket.DISCRETIONARY, SpendBucket.MAYBE):
                ck = (cat_name, elig.value)
                prev_amt, prev_cnt = m_cats[m].get(ck, (ZERO, 0))
                m_cats[m][ck] = (quantize_cents(prev_amt + tx.withdrawals_usd), prev_cnt + 1)
        elif tx.deposits_usd > ZERO and tx.is_refund_offset:
            if elig is SpendBucket.FIXED:
                m_fixed[m] = max(ZERO, quantize_cents(m_fixed[m] - tx.deposits_usd))
            elif elig is SpendBucket.DISCRETIONARY:
                m_disc[m] = max(ZERO, quantize_cents(m_disc[m] - tx.deposits_usd))
            elif elig is SpendBucket.MAYBE:
                m_maybe[m] = max(ZERO, quantize_cents(m_maybe[m] - tx.deposits_usd))
            if elig in (SpendBucket.FIXED, SpendBucket.DISCRETIONARY, SpendBucket.MAYBE):
                ck = (cat_name, elig.value)
                prev_amt, prev_cnt = m_cats[m].get(ck, (ZERO, 0))
                m_cats[m][ck] = (max(ZERO, quantize_cents(prev_amt - tx.deposits_usd)), prev_cnt)

    monthly_rows: list[dict[str, object]] = []
    prev_confirmed: Decimal | None = None
    for m in range(1, 13):
        last_day = calendar.monthrange(selected_year, m)[1]
        m_start = date(selected_year, m, 1).isoformat()
        m_end = date(selected_year, m, last_day).isoformat()
        conf = quantize_cents(m_fixed[m] + m_disc[m])
        upper = quantize_cents(conf + m_maybe[m])
        mom_pct: Decimal | None = None
        if prev_confirmed is not None and prev_confirmed > ZERO and conf > ZERO:
            mom_pct = ((conf - prev_confirmed) / prev_confirmed).quantize(Decimal("0.0001"))
        if conf > ZERO:
            prev_confirmed = conf

        cat_breakdown = [
            {
                "category": cname,
                "raw_category": "" if cname == "(Uncategorized)" else cname,
                "spend_type": stype,
                "amount_usd": amt,
                "tx_count": cnt,
            }
            for (cname, stype), (amt, cnt) in sorted(
                m_cats[m].items(), key=lambda kv: (-kv[1][0], kv[0][0])
            )
            if amt > ZERO
        ]
        monthly_rows.append(
            {
                "month_num": m,
                "row_id": f"month-detail-{selected_year}-{m:02d}",
                "label": MONTH_NAMES[m - 1],
                "date_from": m_start,
                "date_to": m_end,
                "fixed_usd": m_fixed[m],
                "disc_usd": m_disc[m],
                "confirmed_usd": conf,
                "maybe_usd": m_maybe[m],
                "upper_usd": upper,
                "mom_delta_pct": mom_pct,
                "categories": cat_breakdown,
            }
        )

    return monthly_rows, m_fixed, m_disc


def build_mom_svg_chart(
    monthly_amounts: list[tuple[str, Decimal, str, str]],
    *,
    label: str,
    series_data: list[tuple[str, int, list[Decimal]]] | None = None,
) -> dict[str, object]:
    """Build a CSP-safe 12-month bar chart (stacked when multiple categories selected)."""
    chart_top, chart_bottom = 22.0, 150.0
    chart_h = chart_bottom - chart_top
    x_left, x_right = 54.0, 620.0
    slot_w = (x_right - x_left) / 12.0
    bar_w = min(28.0, slot_w * 0.58)

    max_val = max((amt for _, amt, _, _ in monthly_amounts), default=ZERO)
    y_max = max(max_val, Decimal("100.00"))
    non_zero = [amt for _, amt, _, _ in monthly_amounts if amt > ZERO]
    avg_usd = (
        quantize_cents(sum(non_zero, ZERO) / Decimal(len(non_zero))) if non_zero else ZERO
    )
    total_usd = quantize_cents(sum((amt for _, amt, _, _ in monthly_amounts), ZERO))

    bars: list[dict[str, object]] = []
    prev_amt: Decimal | None = None
    peak_label = "—"
    peak_usd = ZERO
    latest_mom_pct: Decimal | None = None

    for idx, (mlbl, amt, d_from, d_to) in enumerate(monthly_amounts):
        cx = x_left + slot_w * (idx + 0.5)
        bx = cx - bar_w / 2.0
        bh = float(amt / y_max) * chart_h if y_max > ZERO else 0.0
        by = chart_bottom - bh
        mom_pct: Decimal | None = None
        if prev_amt is not None and prev_amt > ZERO and amt > ZERO:
            mom_pct = ((amt - prev_amt) / prev_amt).quantize(Decimal("0.0001"))
            latest_mom_pct = mom_pct
        if amt > ZERO:
            prev_amt = amt
        if amt > peak_usd:
            peak_usd = amt
            peak_label = mlbl

        segments: list[dict[str, object]] = []
        if series_data and amt > ZERO and y_max > ZERO:
            cursor_y = chart_bottom
            for cat_name, color_idx, cat_months in series_data:
                seg_amt = cat_months[idx]
                if seg_amt <= ZERO:
                    continue
                seg_h = float(seg_amt / y_max) * chart_h
                seg_y = cursor_y - seg_h
                cursor_y = seg_y
                segments.append(
                    {
                        "category": cat_name,
                        "color_idx": color_idx,
                        "amount_usd": seg_amt,
                        "amount_short": fmt_short_usd(seg_amt),
                        "x": round(bx, 1),
                        "y": round(seg_y, 1),
                        "w": round(bar_w, 1),
                        "h": round(max(seg_h, 1.5), 1),
                    }
                )

        mom_pct_str = (
            f"{mom_pct * Decimal('100'):+.1f}%" if mom_pct is not None else ""
        )
        hover_payload = {
            "month": mlbl,
            "total": f"${amt:,.2f}",
            "mom": mom_pct_str,
            "items": [
                {
                    "cat": str(seg["category"]),
                    "color": int(str(seg["color_idx"])),
                    "amt": f"${seg['amount_usd']:,.2f}",
                }
                for seg in segments
            ],
        }
        mom_suffix = f" ({mom_pct_str} MoM)" if mom_pct_str else ""
        hover_lines = [f"{mlbl} — Total: ${amt:,.2f}{mom_suffix}"]
        for seg in segments:
            hover_lines.append(f"  {seg['category']}: ${seg['amount_usd']:,.2f}")

        bars.append(
            {
                "label": mlbl,
                "amount_usd": amt,
                "amount_short": fmt_short_usd(amt) if amt > ZERO else "",
                "mom_pct": mom_pct,
                "x": round(bx, 1),
                "y": round(by, 1),
                "w": round(bar_w, 1),
                "h": round(bh, 1),
                "value_y": round(max(11.0, by - 4.0), 1),
                "label_x": round(cx, 1),
                "date_from": d_from,
                "date_to": d_to,
                "segments": segments,
                "hover_json": json.dumps(hover_payload),
                "hover_title": "\n".join(hover_lines),
            }
        )

    y_ticks: list[dict[str, object]] = []
    for frac in (Decimal("0"), Decimal("0.5"), Decimal("1")):
        val = quantize_cents(y_max * frac)
        ty = chart_bottom - float(frac) * chart_h
        y_ticks.append({"y": round(ty, 1), "label": fmt_short_usd(val)})

    avg_y: float | None = None
    if avg_usd > ZERO and y_max > ZERO:
        avg_y = round(chart_bottom - float(avg_usd / y_max) * chart_h, 1)

    legend: list[dict[str, object]] = []
    if series_data:
        for cat_name, color_idx, cat_months in series_data:
            cat_total = quantize_cents(sum(cat_months, ZERO))
            legend.append(
                {
                    "name": cat_name,
                    "color_idx": color_idx,
                    "total_usd": cat_total,
                    "avg_usd": quantize_cents(cat_total / Decimal("12")),
                }
            )

    return {
        "label": label,
        "bars": bars,
        "y_ticks": y_ticks,
        "avg_usd": avg_usd,
        "avg_y": avg_y,
        "total_usd": total_usd,
        "peak_label": peak_label,
        "peak_usd": peak_usd,
        "latest_mom_pct": latest_mom_pct,
        "legend": legend,
        "is_stacked": bool(series_data),
    }


def build_mom_trend_chart(
    all_txs: Sequence[BankTransaction],
    *,
    selected_year: int,
    mom_cats: Sequence[str],
    cat_by_key: Mapping[str, CategoryTreeNodeLike],
    m_fixed: Mapping[int, Decimal],
    m_disc: Mapping[int, Decimal],
) -> dict[str, object]:
    """Filter transactions by 0+ selected categories (most-specific wins) and build MoM SVG."""
    cat_key_sets: list[tuple[str, int, set[str]]] = []
    for idx, cat_sel in enumerate(mom_cats):
        mom_ck = normalize_category_key(cat_sel)
        node = cat_by_key.get(mom_ck)
        allowed: set[str] = set()
        if node is not None:
            allowed.add(node.key)
            allowed.update(node.descendant_keys)
        else:
            allowed.add(mom_ck)
        cat_key_sets.append((cat_sel, idx % 8, allowed))

    specificity_order = sorted(cat_key_sets, key=lambda item: len(item[2]))

    m_filtered = {m: ZERO for m in range(1, 13)}
    per_cat_monthly: dict[str, dict[int, Decimal]] = {
        cat_sel: {m: ZERO for m in range(1, 13)} for cat_sel in mom_cats
    }
    if cat_key_sets:
        for tx in all_txs:
            if tx.eligible_expense not in (
                SpendBucket.FIXED,
                SpendBucket.DISCRETIONARY,
                SpendBucket.MAYBE,
            ):
                continue
            tx_ck = normalize_category_key(tx.expense_type)
            matched_cat: str | None = None
            for cat_sel, _, allowed in specificity_order:
                if tx_ck in allowed:
                    matched_cat = cat_sel
                    break
            if matched_cat is None:
                continue
            m = tx.tx_date.month
            if tx.withdrawals_usd > ZERO:
                per_cat_monthly[matched_cat][m] = quantize_cents(
                    per_cat_monthly[matched_cat][m] + tx.withdrawals_usd
                )
            elif tx.deposits_usd > ZERO and tx.is_refund_offset:
                per_cat_monthly[matched_cat][m] = max(
                    ZERO,
                    quantize_cents(per_cat_monthly[matched_cat][m] - tx.deposits_usd),
                )
        for m in range(1, 13):
            m_filtered[m] = quantize_cents(
                sum((per_cat_monthly[cat_sel][m] for cat_sel in mom_cats), ZERO)
            )
    else:
        for m in range(1, 13):
            m_filtered[m] = quantize_cents(m_fixed[m] + m_disc[m])

    mom_chart_series: list[tuple[str, Decimal, str, str]] = []
    for m in range(1, 13):
        last_day = calendar.monthrange(selected_year, m)[1]
        mom_chart_series.append(
            (
                MONTH_NAMES[m - 1],
                m_filtered[m],
                date(selected_year, m, 1).isoformat(),
                date(selected_year, m, last_day).isoformat(),
            )
        )
    if not mom_cats:
        mom_label = "Total Spend (Fixed + Flexible)"
    elif len(mom_cats) <= 3:
        mom_label = " + ".join(mom_cats)
    else:
        mom_label = f"{' + '.join(mom_cats[:2])} +{len(mom_cats) - 2} more"

    series_data: list[tuple[str, int, list[Decimal]]] | None = (
        [
            (cat_sel, color_idx, [per_cat_monthly[cat_sel][m] for m in range(1, 13)])
            for cat_sel, color_idx, _ in cat_key_sets
        ]
        if cat_key_sets
        else None
    )
    return build_mom_svg_chart(mom_chart_series, label=mom_label, series_data=series_data)
