"""Shared tax-lot holding-period helpers and lot-allocation strategies (pure Decimal).

Used by both the multi-decade retirement withdrawal solver (`liquidity_gate.py`) and the
actionable lot-by-lot trade ticket planner (`withdrawal_planner.py`).
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Literal

from centsibility.money import ONE, ZERO, quantize_cents


def one_year_after(acquired_on: date) -> date:
    """Return the exact 1-year anniversary date (Feb 29 maps to Feb 28 in non-leap years)."""
    try:
        return acquired_on.replace(year=acquired_on.year + 1)
    except ValueError:  # Feb 29 -> Feb 28
        return date(acquired_on.year + 1, 2, 28)


def term_for(acquired_on: date, as_of: date) -> Literal["short", "long"]:
    """IRS IRC §1222: long-term means held MORE than 1 year (sold after 1-year anniversary)."""
    return "long" if as_of > one_year_after(acquired_on) else "short"


@dataclass(frozen=True)
class TaxableLotState:
    """A single tax lot tracked in exact Decimal market value and cost basis."""

    lot_id: str
    symbol: str
    acquired_date: date
    cost_basis: Decimal
    market_value: Decimal

    @property
    def unrealized_gain(self) -> Decimal:
        return quantize_cents(self.market_value - self.cost_basis)

    @property
    def basis_ratio(self) -> Decimal:
        if self.market_value <= ZERO:
            return ONE
        return self.cost_basis / self.market_value

    @property
    def gain_rate(self) -> Decimal:
        """Realized gain per $1 of market value sold (negative for loss lots)."""
        return ONE - self.basis_ratio

    @property
    def is_loss(self) -> bool:
        return self.cost_basis > self.market_value

    def is_long_term(self, sale_date: date) -> bool:
        return term_for(self.acquired_date, sale_date) == "long"


@dataclass(frozen=True)
class LotAllocationPlan:
    """Ordered per-lot market-value allocations and human-readable selection reasons."""

    order: tuple[str, ...]
    allocated_mv: dict[str, Decimal]
    reasons: dict[str, str]


class _LotAllocator:
    """Tracks remaining market value and cumulative allocations across multi-phase lot passes."""

    def __init__(self, lots: Sequence[TaxableLotState]) -> None:
        self.rem_mv: dict[str, Decimal] = {lot.lot_id: lot.market_value for lot in lots}
        self.allocated: dict[str, Decimal] = {}
        self.order: list[str] = []
        self.reasons: dict[str, str] = {}

    def take(self, lot: TaxableLotState, amount: Decimal, reason: str = "") -> Decimal:
        avail = self.rem_mv[lot.lot_id]
        sell = quantize_cents(min(avail, amount))
        if sell <= ZERO:
            return ZERO
        self.rem_mv[lot.lot_id] = quantize_cents(max(ZERO, avail - sell))
        if lot.lot_id not in self.allocated:
            self.order.append(lot.lot_id)
            self.allocated[lot.lot_id] = sell
            self.reasons[lot.lot_id] = reason
        else:
            self.allocated[lot.lot_id] = quantize_cents(
                min(lot.market_value, self.allocated[lot.lot_id] + sell)
            )
        return sell

    def to_plan(self) -> LotAllocationPlan:
        return LotAllocationPlan(
            order=tuple(self.order),
            allocated_mv=self.allocated,
            reasons=self.reasons,
        )


def zero_loss_high_basis_sort_key(
    lot: TaxableLotState,
    *,
    sale_date: date | None = None,
    include_symbol: bool = False,
) -> tuple[object, ...]:
    """Skip loss lots unless non-loss lots are exhausted (LT high-basis -> ST -> smallest loss)."""
    is_lt = lot.is_long_term(sale_date) if sale_date is not None else True
    tail: tuple[object, ...] = (
        (lot.acquired_date, lot.symbol.upper(), lot.lot_id)
        if include_symbol
        else (lot.acquired_date, lot.lot_id)
    )
    if not lot.is_loss:
        return (0 if is_lt else 1, -lot.basis_ratio, *tail)
    return (2, lot.basis_ratio, *tail)


def allocate_lots_ordered(
    ordered_lots: Sequence[TaxableLotState],
    *,
    need: Decimal,
    gain_cap: Decimal | None = None,
    reason_fn: Callable[[TaxableLotState], str] | None = None,
) -> LotAllocationPlan:
    """Allocate proceeds sequentially across `ordered_lots`, optionally honoring `gain_cap`."""
    remaining = max(ZERO, quantize_cents(need))
    if remaining <= ZERO or not ordered_lots:
        return LotAllocationPlan((), {}, {})

    alloc = _LotAllocator(ordered_lots)
    net_gain = ZERO
    for lot in ordered_lots:
        if remaining <= ZERO:
            break
        if lot.market_value <= ZERO:
            continue
        sell_lim = min(remaining, lot.market_value)
        gain_rate = lot.gain_rate
        if gain_cap is not None and gain_rate > ZERO:
            room = gain_cap - net_gain
            if room <= ZERO:
                continue
            sell_lim = min(sell_lim, max(ZERO, quantize_cents(room / gain_rate)))
            if sell_lim <= ZERO:
                continue
        reason = reason_fn(lot) if reason_fn is not None else ""
        sold = alloc.take(lot, sell_lim, reason)
        if sold > ZERO:
            remaining = quantize_cents(max(ZERO, remaining - sold))
            # Match exact realized gain/loss rounding when tracking cumulative gain headroom
            if sold >= lot.market_value:
                realized_gl = quantize_cents(lot.market_value - lot.cost_basis)
            else:
                sell_basis = quantize_cents(lot.cost_basis * (sold / lot.market_value))
                realized_gl = quantize_cents(sold - sell_basis)
            net_gain = quantize_cents(net_gain + realized_gl)
    return alloc.to_plan()


def allocate_lots_gain_neutral(
    lots: Sequence[TaxableLotState],
    *,
    need: Decimal,
    sale_date: date,
    gain_cap: Decimal | None = None,
    priority_symbol: str | None = None,
    ytd_net_cg: Decimal = ZERO,
) -> LotAllocationPlan:
    """Pair loss lots with appreciated winners so net realized gain/loss stays near $0."""
    remaining = max(ZERO, quantize_cents(need))
    active = [lot for lot in lots if lot.market_value > ZERO]
    if remaining <= ZERO or not active:
        return LotAllocationPlan((), {}, {})

    prio_sym = priority_symbol.strip().upper() if priority_symbol else ""
    alloc = _LotAllocator(active)
    net_gain = ytd_net_cg

    def _prio(lot: TaxableLotState) -> int:
        return 0 if (prio_sym and lot.symbol.upper() == prio_sym) else 1

    def _lt(lot: TaxableLotState) -> int:
        return 0 if lot.is_long_term(sale_date) else 1

    # Phase 0: Break-even lots ($0 gain/loss)
    for lot in sorted(
        [x for x in active if x.cost_basis == x.market_value],
        key=lambda x: (_prio(x), _lt(x), x.acquired_date, x.symbol.upper(), x.lot_id),
    ):
        if remaining <= ZERO:
            break
        sold = alloc.take(lot, remaining, "Gain-neutral (break-even lot, $0 gain/loss)")
        remaining = quantize_cents(max(ZERO, remaining - sold))

    loss_lots = sorted(
        [x for x in active if x.is_loss],
        key=lambda x: (_prio(x), -x.basis_ratio, x.acquired_date, x.symbol.upper(), x.lot_id),
    )
    gain_lots = sorted(
        [x for x in active if x.market_value > x.cost_basis],
        key=lambda x: (
            _prio(x),
            _lt(x),
            x.basis_ratio,
            x.acquired_date,
            x.symbol.upper(),
            x.lot_id,
        ),
    )

    # Phase 1: Neutralize any pre-existing YTD net capital gain using loss lots
    if net_gain > ZERO and remaining > ZERO:
        for lot in loss_lots:
            if remaining <= ZERO or net_gain <= ZERO:
                break
            if alloc.rem_mv[lot.lot_id] <= ZERO:
                continue
            loss_rate = (lot.cost_basis - lot.market_value) / lot.market_value
            need_val = quantize_cents(net_gain / loss_rate)
            sold = alloc.take(lot, min(remaining, need_val), "Gain-neutral (offsets YTD gains)")
            if sold > ZERO:
                remaining = quantize_cents(max(ZERO, remaining - sold))
                net_gain = quantize_cents(net_gain - sold * loss_rate)

    # Phase 2: Algebraically pair loss + gain lots for exact $0 net gain/loss
    dust = Decimal("0.01")
    max_steps = len(active) * 3 + 4
    steps = 0
    while remaining > dust and steps < max_steps:
        steps += 1
        loss_lot = next((x for x in loss_lots if alloc.rem_mv[x.lot_id] > dust), None)
        gain_lot = next((x for x in gain_lots if alloc.rem_mv[x.lot_id] > dust), None)
        if loss_lot is None or gain_lot is None:
            break
        loss_rate = (loss_lot.cost_basis - loss_lot.market_value) / loss_lot.market_value
        gain_rate = (gain_lot.market_value - gain_lot.cost_basis) / gain_lot.market_value
        x_rem = remaining * gain_rate / (loss_rate + gain_rate)
        x_gain = alloc.rem_mv[gain_lot.lot_id] * gain_rate / loss_rate
        x = quantize_cents(min(alloc.rem_mv[loss_lot.lot_id], x_gain, x_rem))
        y = quantize_cents(
            min(alloc.rem_mv[gain_lot.lot_id], remaining - x, x * loss_rate / gain_rate)
        )
        if x <= ZERO or y <= ZERO:
            break
        sx = alloc.take(loss_lot, x, "Gain-neutral pair (loss offsets gain)")
        sy = alloc.take(gain_lot, y, "Gain-neutral pair (gain offset by loss)")
        if sx + sy <= ZERO:
            break
        remaining = quantize_cents(max(ZERO, remaining - sx - sy))
        net_gain = quantize_cents(net_gain + sy * gain_rate - sx * loss_rate)

    # Phase 3: Fallback — remaining gain lots (LT high-basis, honoring gain_cap), then smallest loss
    if remaining > ZERO:
        rem_gains = sorted(
            [x for x in active if x.market_value > x.cost_basis and alloc.rem_mv[x.lot_id] > ZERO],
            key=lambda x: (_lt(x), -x.basis_ratio, x.acquired_date, x.symbol.upper(), x.lot_id),
        )
        for lot in rem_gains:
            if remaining <= ZERO:
                break
            sell_lim = min(remaining, alloc.rem_mv[lot.lot_id])
            gain_rate = lot.gain_rate
            if gain_cap is not None and gain_rate > ZERO:
                room = gain_cap - net_gain
                if room <= ZERO:
                    continue
                sell_lim = min(sell_lim, max(ZERO, quantize_cents(room / gain_rate)))
            reason = (
                "Long-term high-basis fallback (loss lots paired)"
                if lot.is_long_term(sale_date)
                else "Short-term high-basis fallback (loss lots paired)"
            )
            sold = alloc.take(lot, sell_lim, reason)
            if sold > ZERO:
                remaining = quantize_cents(max(ZERO, remaining - sold))
                net_gain = quantize_cents(net_gain + sold * gain_rate)

    if remaining > ZERO:
        rem_losses = sorted(
            [x for x in active if x.is_loss and alloc.rem_mv[x.lot_id] > ZERO],
            key=lambda x: (x.basis_ratio, x.acquired_date, x.symbol.upper(), x.lot_id),
        )
        for lot in rem_losses:
            if remaining <= ZERO:
                break
            sold = alloc.take(lot, remaining, "Smallest-loss fallback (no gain lots left)")
            remaining = quantize_cents(max(ZERO, remaining - sold))

    return alloc.to_plan()


def allocate_lots_tax_gain_harvest(
    lots: Sequence[TaxableLotState],
    *,
    need: Decimal,
    sale_date: date,
    gain_cap: Decimal | None = None,
    harvest_cap: Decimal | None = None,
    priority_symbol: str | None = None,
    reserve_phase2_room: bool = False,
) -> LotAllocationPlan:
    """Harvest LT gains up to `harvest_cap`, then fill remaining cash via zero-loss high-basis."""
    remaining = max(ZERO, quantize_cents(need))
    active = [lot for lot in lots if lot.market_value > ZERO]
    if remaining <= ZERO or not active:
        return LotAllocationPlan((), {}, {})

    prio_sym = priority_symbol.strip().upper() if priority_symbol else ""
    alloc = _LotAllocator(active)
    net_gain = ZERO

    def _prio(lot: TaxableLotState) -> int:
        return 0 if (prio_sym and lot.symbol.upper() == prio_sym) else 1

    effective_harvest: Decimal | None = harvest_cap
    if gain_cap is not None:
        effective_harvest = (
            gain_cap if effective_harvest is None else min(effective_harvest, gain_cap)
        )

    # Phase 1: Harvest LT winners (lowest basis ratio first) inside effective_harvest cap
    if effective_harvest is None or effective_harvest > ZERO:
        lt_winners = sorted(
            [x for x in active if x.is_long_term(sale_date) and x.market_value > x.cost_basis],
            key=lambda x: (_prio(x), x.basis_ratio, x.acquired_date, x.symbol.upper(), x.lot_id),
        )
        non_loss_high_basis = (
            sorted(
                [x for x in active if x.market_value >= x.cost_basis],
                key=lambda x: (-x.basis_ratio, x.acquired_date, x.lot_id),
            )
            if reserve_phase2_room
            else []
        )
        for lot in lt_winners:
            if remaining <= ZERO:
                break
            gain_rate = lot.gain_rate
            if gain_rate <= ZERO:
                continue
            sell_lim = min(remaining, alloc.rem_mv[lot.lot_id])
            if effective_harvest is not None:
                room = effective_harvest - net_gain
                if room <= ZERO:
                    break
                max_by_room = max(ZERO, quantize_cents(room / gain_rate))
                if reserve_phase2_room and max_by_room < remaining:
                    other_lo = next(
                        (
                            cand
                            for cand in non_loss_high_basis
                            if cand.lot_id != lot.lot_id and alloc.rem_mv[cand.lot_id] > ZERO
                        ),
                        None,
                    )
                    if other_lo is not None:
                        g_lo = other_lo.gain_rate
                        coverable = min(remaining, alloc.rem_mv[other_lo.lot_id])
                        if gain_rate > g_lo >= ZERO and coverable > ZERO:
                            adj_room = room - (remaining * g_lo)
                            if adj_room > ZERO:
                                max_by_room = min(
                                    max_by_room,
                                    quantize_cents(adj_room / (gain_rate - g_lo)),
                                )
                sell_lim = min(sell_lim, max_by_room)
            sold = alloc.take(lot, sell_lim, "Tax-gain harvest (0% Fed LTCG / ACA room)")
            if sold > ZERO:
                remaining = quantize_cents(max(ZERO, remaining - sold))
                net_gain = quantize_cents(net_gain + sold * gain_rate)

    # Phase 2: Fill remaining need using zero-loss high-basis order (respecting gain_cap)
    if remaining > ZERO:
        fallback = sorted(
            [x for x in active if alloc.rem_mv[x.lot_id] > ZERO],
            key=lambda x: zero_loss_high_basis_sort_key(
                x, sale_date=sale_date, include_symbol=bool(priority_symbol)
            ),
        )
        for lot in fallback:
            if remaining <= ZERO:
                break
            sell_lim = min(remaining, alloc.rem_mv[lot.lot_id])
            gain_rate = lot.gain_rate
            if gain_cap is not None and gain_rate > ZERO:
                room = gain_cap - net_gain
                if room <= ZERO:
                    continue
                sell_lim = min(sell_lim, max(ZERO, quantize_cents(room / gain_rate)))
            if lot.is_loss:
                reason = "Loss lot fallback (non-loss lots exhausted)"
            elif lot.is_long_term(sale_date):
                reason = "LT high-basis (0% LTCG/ACA room filled)"
            else:
                reason = "ST high-basis (0% LTCG/ACA room filled)"
            sold = alloc.take(lot, sell_lim, reason)
            if sold > ZERO:
                remaining = quantize_cents(max(ZERO, remaining - sold))
                net_gain = quantize_cents(net_gain + sold * gain_rate)

    return alloc.to_plan()
