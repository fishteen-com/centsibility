"""Pre-59.5 early-retirement liquidity gate, IRS Roth ordering, 5-year ladder, Rule of 55, and SEPP.

All calculations use exact `Decimal` arithmetic (zero IEEE-754 floats).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from centsibility.config import LotSelectionStrategy, SeppMethod, TaxBucket
from centsibility.domain.tax_lots import (
    TaxableLotState,
    allocate_lots_gain_neutral,
    allocate_lots_ordered,
    allocate_lots_tax_gain_harvest,
    zero_loss_high_basis_sort_key,
)
from centsibility.domain.taxes_us_ca import load_irs_single_life
from centsibility.money import ONE, ZERO, ensure_decimal, quantize_cents

PENALTY_FREE_AGE = Decimal("59.5")
RULE_OF_55_AGE = Decimal("55")
DEFAULT_SEPP_RATE = Decimal("0.05")


# ---------------------------------------------------------------------------
# Roth IRA Ordering & 5-Year Conversion Ladder Cohorts (IRC §408A(d)(4))
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RothConversionCohort:
    """Single calendar-year Roth conversion cohort tracked for the 5-year recapture clock."""

    tax_year: int
    taxable_remaining: Decimal
    nontaxable_remaining: Decimal = ZERO

    def is_seasoned(self, current_year: int) -> bool:
        """IRS 5-year clock unlocks on January 1 of (tax_year + 5)."""
        return current_year >= self.tax_year + 5

    @property
    def total_remaining(self) -> Decimal:
        return quantize_cents(self.taxable_remaining + self.nontaxable_remaining)


@dataclass(frozen=True)
class RothAccountState:
    """Aggregate Roth basis state (IRS aggregates all Roth IRAs per person)."""

    total_balance: Decimal
    original_contributions: Decimal
    cohorts: tuple[RothConversionCohort, ...] = ()

    @property
    def total_conversion_principal(self) -> Decimal:
        return quantize_cents(sum((c.total_remaining for c in self.cohorts), ZERO))

    @property
    def earnings_balance(self) -> Decimal:
        basis = self.original_contributions + self.total_conversion_principal
        return quantize_cents(max(ZERO, self.total_balance - basis))

    def penalty_free_available(self, current_year: int, owner_age: Decimal) -> Decimal:
        """Maximum amount withdrawable with $0 tax and $0 early penalty."""
        age = ensure_decimal(owner_age, field_name="owner_age")
        if age >= PENALTY_FREE_AGE:
            return quantize_cents(max(ZERO, self.total_balance))
        seasoned_conv = sum(
            (c.total_remaining for c in self.cohorts if c.is_seasoned(current_year)), ZERO
        )
        return quantize_cents(min(self.total_balance, self.original_contributions + seasoned_conv))


@dataclass(frozen=True)
class RothWithdrawalBreakdown:
    from_contributions: Decimal
    from_seasoned_conversions: Decimal
    from_unseasoned_taxable_conversions: Decimal
    from_unseasoned_nontaxable_conversions: Decimal
    from_earnings: Decimal
    total_withdrawn: Decimal
    taxable_ordinary_income: Decimal
    penalty_base_amount: Decimal
    ending_state: RothAccountState


def record_roth_conversion(
    state: RothAccountState,
    *,
    tax_year: int,
    taxable_converted: Decimal,
    nontaxable_converted: Decimal = ZERO,
) -> RothAccountState:
    """Add a new conversion cohort (merging if same tax_year exists) and increase total balance."""
    taxable = max(ZERO, quantize_cents(ensure_decimal(taxable_converted)))
    nontaxable = max(ZERO, quantize_cents(ensure_decimal(nontaxable_converted)))
    added_total = quantize_cents(taxable + nontaxable)
    if added_total <= ZERO:
        return state

    merged: list[RothConversionCohort] = []
    found = False
    for cohort in state.cohorts:
        if cohort.tax_year == tax_year:
            merged.append(
                RothConversionCohort(
                    tax_year=tax_year,
                    taxable_remaining=quantize_cents(cohort.taxable_remaining + taxable),
                    nontaxable_remaining=quantize_cents(cohort.nontaxable_remaining + nontaxable),
                )
            )
            found = True
        else:
            merged.append(cohort)
    if not found:
        merged.append(
            RothConversionCohort(
                tax_year=tax_year,
                taxable_remaining=taxable,
                nontaxable_remaining=nontaxable,
            )
        )
    merged.sort(key=lambda c: c.tax_year)
    return RothAccountState(
        total_balance=quantize_cents(state.total_balance + added_total),
        original_contributions=state.original_contributions,
        cohorts=tuple(merged),
    )


def withdraw_from_roth(
    state: RothAccountState,
    *,
    amount: Decimal,
    current_year: int,
    owner_age: Decimal,
    allow_penalized: bool = False,
) -> RothWithdrawalBreakdown:
    """Withdraw from Roth IRA following strict IRS ordering rules (IRC §408A(d)(4)).

    Ordering:
    1. Regular contributions (tax-free, penalty-free at any age)
    2. Conversion cohorts FIFO by tax_year (within each cohort: taxable portion before nontaxable)
       - Seasoned (>= tax_year + 5) or age >= 59.5 => $0 tax, $0 penalty
       - Unseasoned & age < 59.5 => taxable portion incurs 10% Fed + 2.5% CA recapture penalty
    3. Earnings (tax-free/penalty-free if age >= 59.5; ordinary income + penalty if < 59.5)
    """
    req = max(ZERO, quantize_cents(ensure_decimal(amount, field_name="amount")))
    age = ensure_decimal(owner_age, field_name="owner_age")
    is_59_5 = age >= PENALTY_FREE_AGE

    if req <= ZERO or state.total_balance <= ZERO:
        return RothWithdrawalBreakdown(
            from_contributions=ZERO,
            from_seasoned_conversions=ZERO,
            from_unseasoned_taxable_conversions=ZERO,
            from_unseasoned_nontaxable_conversions=ZERO,
            from_earnings=ZERO,
            total_withdrawn=ZERO,
            taxable_ordinary_income=ZERO,
            penalty_base_amount=ZERO,
            ending_state=state,
        )

    remaining_need = min(req, state.total_balance)

    # 1. Original contributions
    from_contrib = min(remaining_need, state.original_contributions)
    new_contrib = quantize_cents(state.original_contributions - from_contrib)
    remaining_need = quantize_cents(remaining_need - from_contrib)

    # 2. Conversion cohorts FIFO by tax_year
    from_seasoned = ZERO
    from_unseasoned_taxable = ZERO
    from_unseasoned_nontaxable = ZERO
    updated_cohorts: list[RothConversionCohort] = []

    for cohort in sorted(state.cohorts, key=lambda c: c.tax_year):
        tax_rem = cohort.taxable_remaining
        nontax_rem = cohort.nontaxable_remaining

        if remaining_need > ZERO:
            seasoned = is_59_5 or cohort.is_seasoned(current_year)
            if seasoned or allow_penalized:
                # IRS ordering: taxable conversion dollars come out BEFORE nontaxable in same year
                draw_t = min(remaining_need, tax_rem)
                tax_rem = quantize_cents(tax_rem - draw_t)
                remaining_need = quantize_cents(remaining_need - draw_t)

                draw_nt = min(remaining_need, nontax_rem)
                nontax_rem = quantize_cents(nontax_rem - draw_nt)
                remaining_need = quantize_cents(remaining_need - draw_nt)

                if seasoned:
                    from_seasoned = quantize_cents(from_seasoned + draw_t + draw_nt)
                else:
                    from_unseasoned_taxable = quantize_cents(from_unseasoned_taxable + draw_t)
                    from_unseasoned_nontaxable = quantize_cents(
                        from_unseasoned_nontaxable + draw_nt
                    )

        if tax_rem > ZERO or nontax_rem > ZERO:
            updated_cohorts.append(
                RothConversionCohort(
                    tax_year=cohort.tax_year,
                    taxable_remaining=tax_rem,
                    nontaxable_remaining=nontax_rem,
                )
            )

    # 3. Earnings (only if age >= 59.5 or allow_penalized=True)
    from_earnings = ZERO
    if remaining_need > ZERO and (is_59_5 or allow_penalized):
        available_earnings = max(
            ZERO,
            quantize_cents(
                state.total_balance
                - from_contrib
                - from_seasoned
                - from_unseasoned_taxable
                - from_unseasoned_nontaxable
                - new_contrib
                - sum((c.total_remaining for c in updated_cohorts), ZERO)
            ),
        )
        from_earnings = min(remaining_need, available_earnings)
        remaining_need = quantize_cents(remaining_need - from_earnings)

    total_drawn = quantize_cents(
        from_contrib
        + from_seasoned
        + from_unseasoned_taxable
        + from_unseasoned_nontaxable
        + from_earnings
    )
    taxable_ord = ZERO if is_59_5 else from_earnings
    penalty_base = ZERO if is_59_5 else quantize_cents(from_unseasoned_taxable + from_earnings)

    ending_state = RothAccountState(
        total_balance=quantize_cents(max(ZERO, state.total_balance - total_drawn)),
        original_contributions=new_contrib,
        cohorts=tuple(updated_cohorts),
    )

    return RothWithdrawalBreakdown(
        from_contributions=quantize_cents(from_contrib),
        from_seasoned_conversions=quantize_cents(from_seasoned),
        from_unseasoned_taxable_conversions=quantize_cents(from_unseasoned_taxable),
        from_unseasoned_nontaxable_conversions=quantize_cents(from_unseasoned_nontaxable),
        from_earnings=quantize_cents(from_earnings),
        total_withdrawn=total_drawn,
        taxable_ordinary_income=quantize_cents(taxable_ord),
        penalty_base_amount=penalty_base,
        ending_state=ending_state,
    )


# ---------------------------------------------------------------------------
# Rule of 55 & IRC 72(t) SEPP Pre-59.5 Exemptions
# ---------------------------------------------------------------------------


RULE_OF_55_ELIGIBLE_BUCKETS = frozenset({TaxBucket.TRADITIONAL_401K, TaxBucket.TRADITIONAL_403B})


def is_rule_of_55_exempt(
    *,
    tax_bucket: TaxBucket,
    account_rule_of_55_eligible: bool,
    strategy_enable_rule_of_55: bool,
    separation_age: Decimal,
    current_age: Decimal,
    separation_year: int | None = None,
    birth_year: int | None = None,
) -> bool:
    """Rule of 55 (IRC §72(t)(2)(A)(v)) exempts current-employer 401(k)/403(b) withdrawals
    when separating during or after the calendar year the participant turns age 55.
    """
    if separation_year is not None and birth_year is not None:
        sep = Decimal(separation_year - birth_year)
    else:
        sep = ensure_decimal(separation_age, field_name="separation_age")
    cur = ensure_decimal(current_age, field_name="current_age")
    return (
        strategy_enable_rule_of_55
        and account_rule_of_55_eligible
        and tax_bucket in RULE_OF_55_ELIGIBLE_BUCKETS
        and sep >= RULE_OF_55_AGE
        and cur >= RULE_OF_55_AGE
    )


def _single_life_expectancy_approx(age: int) -> Decimal:
    """IRS Publication 590-B Table I Single Life Expectancy (ages 0-120, exact Decimal)."""
    table = load_irs_single_life()
    clamped = min(max(age, 0), 120)
    return table.get(clamped, Decimal("1.0"))


def compute_sepp_annual_amount(
    *,
    account_balance: Decimal,
    owner_age: int,
    method: SeppMethod = SeppMethod.FIXED_AMORTIZATION,
    interest_rate: Decimal = DEFAULT_SEPP_RATE,
) -> Decimal:
    """Compute annual IRC §72(t) SEPP penalty-free distribution using IRS-approved methods."""
    bal = max(ZERO, ensure_decimal(account_balance, field_name="account_balance"))
    rate = max(ZERO, ensure_decimal(interest_rate, field_name="interest_rate"))
    if bal <= ZERO:
        return ZERO

    life_exp = _single_life_expectancy_approx(owner_age)
    if method is SeppMethod.RMD or rate == ZERO:
        return quantize_cents(bal / life_exp)

    # Fixed amortization / annuitization factor: P * r / (1 - (1 + r)^(-n))
    n = int(life_exp.to_integral_value())
    discount = (ONE + rate) ** (-n)
    denom = ONE - discount
    if denom <= ZERO:
        return quantize_cents(bal / life_exp)
    if method is SeppMethod.FIXED_ANNUITIZATION:
        # Annuity factor adjusted by (1 + r) for beginning-of-year convention
        annuity_factor = denom / rate
        return quantize_cents(bal / annuity_factor)
    return quantize_cents(bal * rate / denom)


def is_sepp_obligation_active(
    *,
    sepp_start_year: int,
    current_year: int,
    owner_age: Decimal,
) -> bool:
    """SEPP must continue until the LATER of 5 full years or reaching age 59.5."""
    age = ensure_decimal(owner_age, field_name="owner_age")
    years_elapsed = current_year - sepp_start_year
    return years_elapsed < 5 or age < PENALTY_FREE_AGE


# ---------------------------------------------------------------------------
# Taxable Brokerage Lot Inventory & Specific-ID Sale Engine
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TaxableSaleResult:
    gross_proceeds: Decimal
    cost_basis_recovered: Decimal
    short_term_gain_loss: Decimal
    long_term_gain_loss: Decimal
    ending_lots: tuple[TaxableLotState, ...]


def _order_lots(
    lots: tuple[TaxableLotState, ...],
    strategy: LotSelectionStrategy,
    sale_date: date | None = None,
) -> list[TaxableLotState]:
    items = [lot for lot in lots if lot.market_value > ZERO]
    if strategy is LotSelectionStrategy.FIFO:
        return sorted(items, key=lambda x: (x.acquired_date, x.lot_id))
    if strategy is LotSelectionStrategy.ZERO_LOSS_HIGH_BASIS:
        return sorted(items, key=lambda x: zero_loss_high_basis_sort_key(x, sale_date=sale_date))
    # HIGH_BASIS_FIRST & TAX_LOSS_THEN_HIGH_BASIS: highest basis_ratio first (losses have ratio > 1)
    return sorted(items, key=lambda x: (-x.basis_ratio, x.acquired_date, x.lot_id))


def _finalize_lot_allocations(
    lots: tuple[TaxableLotState, ...],
    allocated_mv: dict[str, Decimal],
    sale_date: date,
) -> TaxableSaleResult:
    """Apply deduplicated market-value sales to lots and build exact TaxableSaleResult."""
    total_proceeds = ZERO
    total_basis = ZERO
    st_gl = ZERO
    lt_gl = ZERO
    ending: list[TaxableLotState] = []

    for lot in lots:
        if lot.market_value <= ZERO:
            continue
        sell_req = quantize_cents(allocated_mv.get(lot.lot_id, ZERO))
        if sell_req <= ZERO:
            ending.append(lot)
            continue

        if sell_req >= lot.market_value:
            sell_mv = lot.market_value
            sell_basis = lot.cost_basis
            rem_mv = ZERO
            rem_basis = ZERO
        else:
            fraction = sell_req / lot.market_value
            sell_mv = sell_req
            sell_basis = quantize_cents(lot.cost_basis * fraction)
            rem_mv = quantize_cents(lot.market_value - sell_mv)
            rem_basis = quantize_cents(max(ZERO, lot.cost_basis - sell_basis))

        realized_gl = quantize_cents(sell_mv - sell_basis)
        total_proceeds = quantize_cents(total_proceeds + sell_mv)
        total_basis = quantize_cents(total_basis + sell_basis)
        if lot.is_long_term(sale_date):
            lt_gl = quantize_cents(lt_gl + realized_gl)
        else:
            st_gl = quantize_cents(st_gl + realized_gl)

        if rem_mv > ZERO:
            ending.append(
                TaxableLotState(
                    lot_id=lot.lot_id,
                    symbol=lot.symbol,
                    acquired_date=lot.acquired_date,
                    cost_basis=rem_basis,
                    market_value=rem_mv,
                )
            )

    return TaxableSaleResult(
        gross_proceeds=total_proceeds,
        cost_basis_recovered=total_basis,
        short_term_gain_loss=st_gl,
        long_term_gain_loss=lt_gl,
        ending_lots=tuple(ending),
    )


def sell_taxable_lots(
    lots: tuple[TaxableLotState, ...],
    *,
    proceeds_needed: Decimal,
    sale_date: date,
    strategy: LotSelectionStrategy = LotSelectionStrategy.HIGH_BASIS_FIRST,
    max_net_gain_allowed: Decimal | None = None,
    gain_harvest_cap: Decimal | None = None,
) -> TaxableSaleResult:
    """Sell specific-ID taxable lots to raise `proceeds_needed`, optionally capping net gain.

    When `max_net_gain_allowed` is set (for ACA 400% FPL MAGI budgeting), the engine sells loss
    and high-basis lots first and stops precisely at the gain ceiling if further sales would
    breach `max_net_gain_allowed`.
    """
    need = max(ZERO, quantize_cents(ensure_decimal(proceeds_needed, field_name="proceeds_needed")))
    gain_cap = (
        None
        if max_net_gain_allowed is None
        else ensure_decimal(max_net_gain_allowed, field_name="max_net_gain_allowed")
    )
    harvest_cap = (
        None
        if gain_harvest_cap is None
        else ensure_decimal(gain_harvest_cap, field_name="gain_harvest_cap")
    )

    if need <= ZERO or not lots:
        return TaxableSaleResult(ZERO, ZERO, ZERO, ZERO, lots)

    if strategy is LotSelectionStrategy.GAIN_NEUTRAL:
        plan = allocate_lots_gain_neutral(lots, need=need, sale_date=sale_date, gain_cap=gain_cap)
    elif strategy is LotSelectionStrategy.TAX_GAIN_HARVEST:
        plan = allocate_lots_tax_gain_harvest(
            lots,
            need=need,
            sale_date=sale_date,
            gain_cap=gain_cap,
            harvest_cap=harvest_cap,
        )
    else:
        ordered = _order_lots(lots, strategy, sale_date)
        plan = allocate_lots_ordered(ordered, need=need, gain_cap=gain_cap)

    return _finalize_lot_allocations(lots, plan.allocated_mv, sale_date)
