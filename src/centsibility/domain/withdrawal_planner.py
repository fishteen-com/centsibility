"""Actionable Lot-by-Lot Cash-Buffer Withdrawal & Trade-Ticket Planner.

Answers "which exact account, stock, tax lot, and share count should I sell right now to build
my spending cash buffer while minimizing Federal + CA taxes and avoiding ACA 400% FPL cliffs?"
All math uses exact `Decimal` (zero floats).
"""

from __future__ import annotations

import enum
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from centsibility.config import FilingStatus, TaxBucket
from centsibility.domain.aca_covered_ca import compute_fpl_usd
from centsibility.domain.real_estate import compute_monthly_housing_summary
from centsibility.domain.tax_lots import (
    TaxableLotState,
    allocate_lots_gain_neutral,
    allocate_lots_ordered,
    allocate_lots_tax_gain_harvest,
    one_year_after,
    term_for,
)
from centsibility.domain.taxes_us_ca import (
    TaxInput,
    calculate_taxes,
    zero_pct_ltcg_gross_ceiling,
)
from centsibility.money import HUNDRED, ONE, ZERO, quantize_cents
from centsibility.storage.models import ProfileState, SpendingState, UiAccount, UiTaxLot

NEAR_LONG_TERM_DAYS = 45
SHARE_QUANT = Decimal("0.0001")
ANNUAL_CAPITAL_LOSS_DEDUCTION_LIMIT = Decimal("3000.00")


class WithdrawalPlanStrategy(enum.StrEnum):
    TAX_ACA_OPTIMIZED = "tax_aca_optimized"
    GAIN_NEUTRAL = "gain_neutral"
    ZERO_LOSS_HIGH_BASIS = "zero_loss_high_basis"
    TAX_GAIN_HARVEST = "tax_gain_harvest"
    CONCENTRATED_DERISK = "concentrated_derisk"
    TAX_LOSS_THEN_HIGH_BASIS = "tax_loss_then_high_basis"
    FIFO = "fifo"


@dataclass(frozen=True)
class LotTradeRecommendation:
    """Single actionable lot sale to execute at the brokerage."""

    account_id: str
    account_name: str
    lot_id: str
    symbol: str
    lot_number: str | None
    acquired_date: date
    term: str  # "long" | "short"
    days_to_long_term: int | None
    total_shares: Decimal
    shares_to_sell: Decimal
    pct_of_lot: Decimal
    unit_price_usd: Decimal
    gross_proceeds_usd: Decimal
    cost_basis_usd: Decimal
    realized_gain_loss_usd: Decimal
    reason: str


@dataclass(frozen=True)
class CashBufferPlan:
    """Complete trade ticket + tax/ACA impact summary for raising a spending cash buffer."""

    sale_date: date
    strategy: WithdrawalPlanStrategy
    priority_symbol: str | None
    gross_up_for_tax: bool

    current_cash_usd: Decimal
    monthly_spending_usd: Decimal
    current_runway_months: Decimal
    target_buffer_months: int
    target_cash_usd: Decimal
    target_net_cash_to_raise_usd: Decimal

    trades: tuple[LotTradeRecommendation, ...]
    total_gross_proceeds_usd: Decimal
    total_cost_basis_usd: Decimal
    total_st_gain_loss_usd: Decimal
    total_lt_gain_loss_usd: Decimal
    total_net_gain_loss_usd: Decimal
    est_fed_tax_delta_usd: Decimal
    est_ca_tax_delta_usd: Decimal
    est_total_tax_delta_usd: Decimal
    net_cash_to_buffer_usd: Decimal
    unfunded_gap_usd: Decimal
    post_sale_cash_usd: Decimal
    post_sale_runway_months: Decimal

    aca_target_ceiling_usd: Decimal | None
    aca_projected_magi_usd: Decimal
    aca_headroom_remaining_usd: Decimal | None
    warnings: tuple[str, ...]


def _estimate_monthly_total_spending(
    profile: ProfileState | None,
    spending: SpendingState | None,
    *,
    as_of: date | None = None,
) -> Decimal:
    """Compute active monthly living + modeled housing outflow as of `as_of`.

    Excludes `ends_at_retirement` items once all household members are retired on `as_of`,
    and excludes `ends_on_date` items whose `end_date` is already in the past.
    """
    ref_date = as_of or date.today()
    is_retired = (
        profile is not None
        and bool(profile.household.members)
        and all(ref_date >= m.retirement_date for m in profile.household.members)
    )
    if spending is None:
        monthly_non_housing = ZERO
    else:
        prof = spending.to_spending_profile()
        dated_active = sum(
            (amt for _, amt, end_dt in prof.dated_expenses if end_dt >= ref_date),
            ZERO,
        )
        work_active = ZERO if is_retired else prof.ends_at_retirement_usd
        annual_non_housing = (
            prof.essential_ongoing_usd + prof.discretionary_ongoing_usd + work_active + dated_active
        )
        monthly_non_housing = quantize_cents(annual_non_housing / Decimal("12"))
    housing = compute_monthly_housing_summary(
        profile.primary_residence_ca if profile is not None else None,
        profile.foreign_rental_properties if profile is not None else (),
    )
    return quantize_cents(monthly_non_housing + housing.net_housing_monthly_usd)


def _tax_delta_for_sale(
    *,
    filing_status: FilingStatus,
    tax_year: int,
    ytd_ordinary_usd: Decimal,
    ytd_stcg_usd: Decimal,
    ytd_ltcg_usd: Decimal,
    added_st_gl: Decimal,
    added_lt_gl: Decimal,
) -> tuple[Decimal, Decimal]:
    """Compute exact marginal (Fed, CA) tax delta from realizing `added_st_gl` & `added_lt_gl`."""
    base = calculate_taxes(
        TaxInput(
            tax_year=tax_year,
            filing_status=filing_status,
            ordinary_income=max(ZERO, ytd_ordinary_usd),
            short_term_capital_gains=ytd_stcg_usd,
            long_term_capital_gains=ytd_ltcg_usd,
        )
    )
    after = calculate_taxes(
        TaxInput(
            tax_year=tax_year,
            filing_status=filing_status,
            ordinary_income=max(ZERO, ytd_ordinary_usd),
            short_term_capital_gains=ytd_stcg_usd + added_st_gl,
            long_term_capital_gains=ytd_ltcg_usd + added_lt_gl,
        )
    )
    fed_delta = quantize_cents(max(ZERO, after.federal_total_tax - base.federal_total_tax))
    ca_delta = quantize_cents(max(ZERO, after.ca_total_tax - base.ca_total_tax))
    return fed_delta, ca_delta


def _zero_pct_ltcg_gross_ceiling(
    filing_status: FilingStatus,
    spouses_65_plus: int = 0,
) -> Decimal:
    """Gross income ceiling where Federal Long-Term Capital Gains remain in the 0% bracket."""
    return zero_pct_ltcg_gross_ceiling(filing_status, spouses_65_plus=spouses_65_plus)


def _spouses_65_plus(profile: ProfileState | None, as_of: date) -> int:
    if profile is None:
        return 0
    count = 0
    for member in profile.household.members:
        age = as_of.year - member.birth_date.year - (
            1 if (as_of.month, as_of.day) < (member.birth_date.month, member.birth_date.day) else 0
        )
        if age >= 65:
            count += 1
    return count


def _lot_priority_key(
    lot: UiTaxLot,
    *,
    sale_date: date,
    strategy: WithdrawalPlanStrategy,
    priority_symbol: str | None,
) -> tuple[object, ...]:
    """Deterministic ordering key matching the user's chosen withdrawal strategy."""
    val = lot.current_value_usd
    basis_ratio = (lot.cost_basis_usd / val) if val > ZERO else ONE
    is_loss = lot.cost_basis_usd > val
    is_long = term_for(lot.acquired_date, sale_date) == "long"
    prio_sym = priority_symbol.strip().upper() if priority_symbol else ""
    is_prio = bool(prio_sym and lot.symbol.upper() == prio_sym)

    if strategy is WithdrawalPlanStrategy.FIFO:
        return (lot.acquired_date, lot.symbol.upper(), lot.id)

    if strategy is WithdrawalPlanStrategy.ZERO_LOSS_HIGH_BASIS:
        # Skip loss lots unless non-loss lots are exhausted:
        # 0) LT break-even/gain (highest basis first), 1) ST break-even/gain (highest basis first),
        # 2) Loss fallback (smallest % loss first, i.e., lowest basis_ratio > 1)
        if not is_loss:
            tier = 0 if is_long else 1
            return (tier, -basis_ratio, lot.acquired_date, lot.symbol.upper(), lot.id)
        return (2, basis_ratio, lot.acquired_date, lot.symbol.upper(), lot.id)

    if strategy is WithdrawalPlanStrategy.CONCENTRATED_DERISK and prio_sym:
        # 1) Loss lots of priority symbol, 2) LT high-basis of priority symbol,
        # 3) ST of priority symbol, 4) Loss lots of other tickers, 5) LT high-basis other, 6) ST
        if is_prio:
            tier = 0 if is_loss else (1 if is_long else 2)
        else:
            tier = 3 if is_loss else (4 if is_long else 5)
        return (tier, -basis_ratio, lot.acquired_date, lot.symbol.upper(), lot.id)

    if strategy is WithdrawalPlanStrategy.TAX_LOSS_THEN_HIGH_BASIS:
        # Loss lots first, then highest basis ratio (preferring LT over ST at similar basis)
        tier = 0 if is_loss else (1 if is_long else 2)
        return (tier, -basis_ratio, lot.acquired_date, lot.symbol.upper(), lot.id)

    # Default TAX_ACA_OPTIMIZED: Loss lots -> LT highest-basis -> ST highest-basis
    tier = 0 if is_loss else (1 if is_long else 2)
    return (tier, -basis_ratio, lot.acquired_date, lot.symbol.upper(), lot.id)


def _reason_for_lot(
    lot: UiTaxLot,
    *,
    term: str,
    strategy: WithdrawalPlanStrategy,
    priority_symbol: str | None,
) -> str:
    is_loss = lot.cost_basis_usd > lot.current_value_usd
    if strategy is WithdrawalPlanStrategy.ZERO_LOSS_HIGH_BASIS:
        if is_loss:
            return "Loss lot fallback (non-loss lots exhausted)"
        if term == "long":
            return "Long-term highest basis (skips loss lots)"
        return "Short-term highest basis (skips loss lots)"
    if is_loss:
        return "Tax-loss harvest (reduces taxable gain)"
    if (
        strategy is WithdrawalPlanStrategy.CONCENTRATED_DERISK
        and priority_symbol
        and lot.symbol.upper() == priority_symbol.strip().upper()
    ):
        return f"De-risk {lot.symbol.upper()} ({term.upper()} high-basis)"
    if strategy is WithdrawalPlanStrategy.FIFO:
        return f"FIFO oldest lot ({term.upper()})"
    if term == "long":
        return "Long-term highest basis (lowest tax per $1)"
    return "Short-term fallback (LT/loss lots exhausted)"


def _build_trades_from_allocations(
    lots_by_id: dict[str, UiTaxLot],
    allocation_order: Sequence[str],
    allocated_values: dict[str, Decimal],
    reasons: dict[str, str],
    *,
    sale_date: date,
    account_names: dict[str, str],
) -> tuple[list[LotTradeRecommendation], Decimal, Decimal, Decimal, Decimal]:
    """Convert deduplicated lot-value allocations into exact share-quantized trade tickets."""
    trades: list[LotTradeRecommendation] = []
    tot_proceeds = ZERO
    tot_basis = ZERO
    st_gl = ZERO
    lt_gl = ZERO

    for lot_id in allocation_order:
        sell_val = quantize_cents(allocated_values.get(lot_id, ZERO))
        if sell_val <= ZERO:
            continue
        lot = lots_by_id[lot_id]
        if lot.current_value_usd <= ZERO or lot.quantity <= ZERO:
            continue

        frac = min(ONE, sell_val / lot.current_value_usd)
        shares_to_sell = (
            lot.quantity
            if frac >= ONE
            else (lot.quantity * frac).quantize(SHARE_QUANT, rounding=ROUND_HALF_UP)
        )
        if shares_to_sell <= ZERO:
            continue
        actual_frac = min(ONE, shares_to_sell / lot.quantity)
        proceeds = (
            lot.current_value_usd
            if actual_frac >= ONE
            else quantize_cents(lot.current_value_usd * actual_frac)
        )
        basis = (
            lot.cost_basis_usd
            if actual_frac >= ONE
            else quantize_cents(lot.cost_basis_usd * actual_frac)
        )
        gain_loss = quantize_cents(proceeds - basis)
        unit_price = (
            lot.current_price_usd
            if lot.current_price_usd is not None and lot.current_price_usd > ZERO
            else quantize_cents(lot.current_value_usd / lot.quantity)
        )
        term = term_for(lot.acquired_date, sale_date)
        days_to_lt: int | None = None
        if term == "short":
            lt_date = one_year_after(lot.acquired_date)
            days_to_lt = max(0, (lt_date - sale_date).days + 1)

        trades.append(
            LotTradeRecommendation(
                account_id=lot.account_id,
                account_name=account_names.get(lot.account_id, lot.account_id),
                lot_id=lot.id,
                symbol=lot.symbol.upper(),
                lot_number=lot.lot_number,
                acquired_date=lot.acquired_date,
                term=term,
                days_to_long_term=days_to_lt,
                total_shares=lot.quantity,
                shares_to_sell=shares_to_sell,
                pct_of_lot=quantize_cents(actual_frac * HUNDRED),
                unit_price_usd=unit_price,
                gross_proceeds_usd=proceeds,
                cost_basis_usd=basis,
                realized_gain_loss_usd=gain_loss,
                reason=reasons[lot_id],
            )
        )

        tot_proceeds = quantize_cents(tot_proceeds + proceeds)
        tot_basis = quantize_cents(tot_basis + basis)
        if term == "long":
            lt_gl = quantize_cents(lt_gl + gain_loss)
        else:
            st_gl = quantize_cents(st_gl + gain_loss)

    return trades, tot_proceeds, tot_basis, st_gl, lt_gl


def _to_lot_candidates(lots: Sequence[UiTaxLot]) -> list[TaxableLotState]:
    return [
        TaxableLotState(
            lot_id=lot.id,
            symbol=lot.symbol.upper(),
            acquired_date=lot.acquired_date,
            cost_basis=lot.cost_basis_usd,
            market_value=lot.current_value_usd,
        )
        for lot in lots
        if lot.current_value_usd > ZERO and lot.quantity > ZERO
    ]


def _select_lots_gain_neutral(
    valid_lots: list[UiTaxLot],
    *,
    gross_target: Decimal,
    sale_date: date,
    account_names: dict[str, str],
    priority_symbol: str | None,
    ytd_net_cg: Decimal,
) -> tuple[list[LotTradeRecommendation], Decimal, Decimal, Decimal, Decimal]:
    """Pair loss lots with appreciated gain lots so net realized gain/loss stays near $0."""
    plan = allocate_lots_gain_neutral(
        _to_lot_candidates(valid_lots),
        need=gross_target,
        sale_date=sale_date,
        priority_symbol=priority_symbol,
        ytd_net_cg=ytd_net_cg,
    )
    return _build_trades_from_allocations(
        {lot.id: lot for lot in valid_lots},
        plan.order,
        plan.allocated_mv,
        plan.reasons,
        sale_date=sale_date,
        account_names=account_names,
    )


def _select_lots_tax_gain_harvest(
    valid_lots: list[UiTaxLot],
    *,
    gross_target: Decimal,
    sale_date: date,
    account_names: dict[str, str],
    priority_symbol: str | None,
    harvest_gain_room: Decimal,
) -> tuple[list[LotTradeRecommendation], Decimal, Decimal, Decimal, Decimal]:
    """Harvest LT gains within 0% Fed LTCG & ACA headroom, then fill remainder with high-basis."""
    plan = allocate_lots_tax_gain_harvest(
        _to_lot_candidates(valid_lots),
        need=gross_target,
        sale_date=sale_date,
        harvest_cap=max(ZERO, quantize_cents(harvest_gain_room)),
        priority_symbol=priority_symbol,
        reserve_phase2_room=True,
    )
    return _build_trades_from_allocations(
        {lot.id: lot for lot in valid_lots},
        plan.order,
        plan.allocated_mv,
        plan.reasons,
        sale_date=sale_date,
        account_names=account_names,
    )


def _select_lots_for_gross_target(
    ordered_lots: list[UiTaxLot],
    *,
    gross_target: Decimal,
    sale_date: date,
    account_names: dict[str, str],
    strategy: WithdrawalPlanStrategy,
    priority_symbol: str | None,
) -> tuple[list[LotTradeRecommendation], Decimal, Decimal, Decimal, Decimal]:
    lots_by_id = {lot.id: lot for lot in ordered_lots}

    def _reason(cand: TaxableLotState) -> str:
        lot = lots_by_id[cand.lot_id]
        return _reason_for_lot(
            lot,
            term=term_for(lot.acquired_date, sale_date),
            strategy=strategy,
            priority_symbol=priority_symbol,
        )

    plan = allocate_lots_ordered(
        _to_lot_candidates(ordered_lots),
        need=gross_target,
        reason_fn=_reason,
    )
    return _build_trades_from_allocations(
        lots_by_id,
        plan.order,
        plan.allocated_mv,
        plan.reasons,
        sale_date=sale_date,
        account_names=account_names,
    )


def plan_cash_buffer_withdrawal(
    *,
    profile: ProfileState | None,
    accounts: list[UiAccount],
    lots: list[UiTaxLot],
    spending: SpendingState | None,
    target_buffer_months: int = 18,
    custom_raise_usd: Decimal | None = None,
    sale_date: date | None = None,
    strategy: WithdrawalPlanStrategy = WithdrawalPlanStrategy.TAX_ACA_OPTIMIZED,
    priority_symbol: str | None = None,
    ytd_ordinary_income_usd: Decimal = ZERO,
    ytd_stcg_usd: Decimal = ZERO,
    ytd_ltcg_usd: Decimal = ZERO,
    gross_up_for_tax: bool = True,
) -> CashBufferPlan:
    """Build an exact lot-by-lot trade ticket to fund the desired spending cash buffer."""
    as_of = sale_date or date.today()
    filing_status = profile.household.filing_status if profile else FilingStatus.MFJ
    account_names = {a.id: a.name for a in accounts}

    current_cash = quantize_cents(
        sum(
            (a.balance_usd for a in accounts if a.tax_bucket is TaxBucket.CASH_TREASURY),
            ZERO,
        )
    )
    monthly_spend = _estimate_monthly_total_spending(profile, spending, as_of=as_of)
    current_runway = (
        quantize_cents(current_cash / monthly_spend) if monthly_spend > ZERO else ZERO
    )
    target_cash = quantize_cents(monthly_spend * Decimal(max(0, target_buffer_months)))

    if custom_raise_usd is not None and custom_raise_usd > ZERO:
        target_net_raise = quantize_cents(custom_raise_usd)
    else:
        target_net_raise = quantize_cents(max(ZERO, target_cash - current_cash))

    aca_ceiling: Decimal | None = None
    if profile is not None and profile.aca_covered_ca.enabled:
        fpl = compute_fpl_usd(profile.household.household_size)
        aca_ceiling = quantize_cents(fpl * profile.aca_covered_ca.target_fpl_ceiling_pct)

    valid_lots = [lot for lot in lots if lot.current_value_usd > ZERO and lot.quantity > ZERO]
    ordered_lots = sorted(
        valid_lots,
        key=lambda x: _lot_priority_key(
            x, sale_date=as_of, strategy=strategy, priority_symbol=priority_symbol
        ),
    )

    ytd_total_income = quantize_cents(ytd_ordinary_income_usd + ytd_stcg_usd + ytd_ltcg_usd)
    zero_ltcg_ceiling = _zero_pct_ltcg_gross_ceiling(
        filing_status, spouses_65_plus=_spouses_65_plus(profile, as_of)
    )
    fed_0_room = max(ZERO, quantize_cents(zero_ltcg_ceiling - ytd_total_income))
    if aca_ceiling is not None:
        aca_room = max(ZERO, quantize_cents(aca_ceiling - ytd_total_income))
        harvest_gain_room = min(fed_0_room, aca_room)
    else:
        harvest_gain_room = fed_0_room

    # Fixed-point tax gross-up loop so net proceeds after Fed + CA tax hit `target_net_raise`
    gross_request = target_net_raise
    trades: list[LotTradeRecommendation] = []
    tot_proceeds = ZERO
    tot_basis = ZERO
    st_gl = ZERO
    lt_gl = ZERO
    fed_delta = ZERO
    ca_delta = ZERO

    max_iters = 8 if gross_up_for_tax else 1
    for _ in range(max_iters):
        if strategy is WithdrawalPlanStrategy.GAIN_NEUTRAL:
            trades, tot_proceeds, tot_basis, st_gl, lt_gl = _select_lots_gain_neutral(
                valid_lots,
                gross_target=gross_request,
                sale_date=as_of,
                account_names=account_names,
                priority_symbol=priority_symbol,
                ytd_net_cg=quantize_cents(ytd_stcg_usd + ytd_ltcg_usd),
            )
        elif strategy is WithdrawalPlanStrategy.TAX_GAIN_HARVEST:
            trades, tot_proceeds, tot_basis, st_gl, lt_gl = _select_lots_tax_gain_harvest(
                valid_lots,
                gross_target=gross_request,
                sale_date=as_of,
                account_names=account_names,
                priority_symbol=priority_symbol,
                harvest_gain_room=harvest_gain_room,
            )
        else:
            trades, tot_proceeds, tot_basis, st_gl, lt_gl = _select_lots_for_gross_target(
                ordered_lots,
                gross_target=gross_request,
                sale_date=as_of,
                account_names=account_names,
                strategy=strategy,
                priority_symbol=priority_symbol,
            )
        fed_delta, ca_delta = _tax_delta_for_sale(
            filing_status=filing_status,
            tax_year=as_of.year,
            ytd_ordinary_usd=ytd_ordinary_income_usd,
            ytd_stcg_usd=ytd_stcg_usd,
            ytd_ltcg_usd=ytd_ltcg_usd,
            added_st_gl=st_gl,
            added_lt_gl=lt_gl,
        )
        total_tax = quantize_cents(fed_delta + ca_delta)
        needed_gross = quantize_cents(target_net_raise + total_tax)
        if not gross_up_for_tax or abs(needed_gross - gross_request) <= Decimal("1.00"):
            break
        # Stop if we already exhausted all available lots
        if tot_proceeds < gross_request - Decimal("1.00"):
            break
        gross_request = needed_gross

    total_tax = quantize_cents(fed_delta + ca_delta)
    net_cash = quantize_cents(max(ZERO, tot_proceeds - total_tax))
    unfunded_gap = quantize_cents(max(ZERO, target_net_raise - net_cash))
    post_sale_cash = quantize_cents(current_cash + net_cash)
    post_runway = (
        quantize_cents(post_sale_cash / monthly_spend) if monthly_spend > ZERO else ZERO
    )

    net_gl = quantize_cents(st_gl + lt_gl)
    total_net_cg = quantize_cents(ytd_stcg_usd + ytd_ltcg_usd + net_gl)
    # IRC §1211(b): net capital losses reduce AGI/MAGI by at most $3,000/yr; excess carries forward
    magi_cg_impact = max(-ANNUAL_CAPITAL_LOSS_DEDUCTION_LIMIT, total_net_cg)
    projected_magi = quantize_cents(max(ZERO, ytd_ordinary_income_usd + magi_cg_impact))

    aca_headroom: Decimal | None = None
    if aca_ceiling is not None:
        aca_headroom = quantize_cents(aca_ceiling - projected_magi)

    warnings: list[str] = []
    if aca_headroom is not None and aca_headroom < ZERO:
        warnings.append(
            f"Projected MAGI (${projected_magi:,.2f}) exceeds your ACA target ceiling "
            f"(${aca_ceiling:,.2f}) by ${abs(aca_headroom):,.2f} — consider splitting sales "
            "across two tax years or supplementing with $0-MAGI cash/Roth basis."
        )
    if total_net_cg < -ANNUAL_CAPITAL_LOSS_DEDUCTION_LIMIT:
        carryforward = quantize_cents(-total_net_cg - ANNUAL_CAPITAL_LOSS_DEDUCTION_LIMIT)
        warnings.append(
            f"Capital loss carryforward: net realized loss (${abs(total_net_cg):,.2f}) exceeds the "
            f"$3,000 annual ordinary-income deduction limit — ${carryforward:,.2f} carries forward "
            "indefinitely to offset future capital gains or $3,000/yr of ordinary income."
        )
    if strategy is WithdrawalPlanStrategy.TAX_GAIN_HARVEST and ca_delta > ZERO:
        warnings.append(
            f"California LTCG parity note: gains inside your 0% Federal LTCG cap remain taxable "
            f"as ordinary income in California (est. CA tax ${ca_delta:,.2f} included above)."
        )
    near_lt = [
        t
        for t in trades
        if t.days_to_long_term is not None and t.days_to_long_term <= NEAR_LONG_TERM_DAYS
    ]
    for t in near_lt:
        warnings.append(
            f"{t.symbol} lot acquired {t.acquired_date} turns Long-Term in "
            f"{t.days_to_long_term} day(s) — waiting avoids higher short-term Federal rates."
        )
    loss_trades = [t for t in trades if t.realized_gain_loss_usd < ZERO]
    if loss_trades:
        loss_symbols = {t.symbol.upper() for t in loss_trades}
        recent_buys = sorted(
            {
                (lot.symbol.upper(), lot.acquired_date)
                for lot in valid_lots
                if lot.symbol.upper() in loss_symbols
                and 0 <= (as_of - lot.acquired_date).days <= 30
            }
        )
        if recent_buys:
            details = ", ".join(f"{sym} ({dt.isoformat()})" for sym, dt in recent_buys)
            warnings.append(
                f"Active wash-sale risk (IRC §1091): recent purchase within 30 days of "
                f"{as_of.isoformat()} detected for {details}. Selling at a loss may disallow "
                "the loss deduction unless you sell the recently purchased lot too or wait 31 days."
            )
        warnings.append(
            "Wash-sale reminder: avoid repurchasing any loss-harvested ticker across taxable "
            "and IRA accounts for 30 days before/after the sale date."
        )
    if unfunded_gap > Decimal("1.00") and target_net_raise > ZERO:
        warnings.append(
            f"Taxable lots cover ${net_cash:,.2f} of ${target_net_raise:,.2f} needed "
            f"(shortfall ${unfunded_gap:,.2f}); fund the remainder from Roth contributions or "
            "seasoned Roth conversions."
        )

    return CashBufferPlan(
        sale_date=as_of,
        strategy=strategy,
        priority_symbol=priority_symbol.strip().upper() if priority_symbol else None,
        gross_up_for_tax=gross_up_for_tax,
        current_cash_usd=current_cash,
        monthly_spending_usd=monthly_spend,
        current_runway_months=current_runway,
        target_buffer_months=target_buffer_months,
        target_cash_usd=target_cash,
        target_net_cash_to_raise_usd=target_net_raise,
        trades=tuple(trades),
        total_gross_proceeds_usd=tot_proceeds,
        total_cost_basis_usd=tot_basis,
        total_st_gain_loss_usd=st_gl,
        total_lt_gain_loss_usd=lt_gl,
        total_net_gain_loss_usd=net_gl,
        est_fed_tax_delta_usd=fed_delta,
        est_ca_tax_delta_usd=ca_delta,
        est_total_tax_delta_usd=total_tax,
        net_cash_to_buffer_usd=net_cash,
        unfunded_gap_usd=unfunded_gap,
        post_sale_cash_usd=post_sale_cash,
        post_sale_runway_months=post_runway,
        aca_target_ceiling_usd=aca_ceiling,
        aca_projected_magi_usd=projected_magi,
        aca_headroom_remaining_usd=aca_headroom,
        warnings=tuple(warnings),
    )
