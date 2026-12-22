"""Shared simulation bootstrapping helpers for Monte Carlo and Shiller historical backtesting.

Centralizes weighted asset-class allocation, Social Security schedules, tax gross-up,
default Guyton-Klinger guardrails, and Year-1 withdrawal-rate anchoring so both stochastic
and historical engines stay mathematically aligned.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import ROUND_HALF_UP, Decimal

from centsibility.config import CentsibilityConfig, GuardrailsConfig, TaxBucket
from centsibility.domain.tax_lots import TaxableLotState
from centsibility.money import ONE, TWELVE, ZERO, ensure_decimal, quantize_cents
from centsibility.simulation.deterministic import compute_ss_claiming_multiplier

_WEIGHT_QUANT = Decimal("0.0001")
_MAX_EFFECTIVE_TAX_RATE = Decimal("0.50")


def default_guardrails() -> GuardrailsConfig:
    """Return canonical default Guyton-Klinger guardrails when none are configured."""
    return GuardrailsConfig(
        initial_withdrawal_rate=Decimal("0.040"),
        upper_guardrail_factor=Decimal("1.20"),
        lower_guardrail_factor=Decimal("0.80"),
        adjustment_pct=Decimal("0.10"),
        respect_essential_floor=True,
    )


def compute_tax_grossup(effective_tax_rate: Decimal) -> Decimal:
    """Return `1 / (1 - clamped_rate)` multiplier converting net spending to gross draw."""
    rate = min(max(ZERO, ensure_decimal(effective_tax_rate)), _MAX_EFFECTIVE_TAX_RATE)
    return ONE / (ONE - rate)


def split_initial_spending_and_floor(
    *,
    spend0: Decimal,
    floor0: Decimal,
    mort_nom: Decimal,
    non_housing_spending_schedule_real: Sequence[Decimal] | None,
    housing_schedule_nominal: Sequence[Decimal] | None,
) -> tuple[Decimal, Decimal]:
    """Separate base non-housing spending and floor from fixed nominal housing outflows."""
    if non_housing_spending_schedule_real:
        return max(ZERO, ensure_decimal(non_housing_spending_schedule_real[0])), floor0
    if housing_schedule_nominal:
        init_housing = max(ZERO, ensure_decimal(housing_schedule_nominal[0]))
        return max(ZERO, spend0 - init_housing), floor0
    return max(ZERO, spend0 - mort_nom), max(ZERO, floor0 - mort_nom)


def compute_year1_anchor_withdrawal_rate(
    *,
    port0: Decimal,
    base_non_mort: Decimal,
    mort_nom: Decimal,
    mortgage_years_remaining: int,
    housing_schedule_nominal: Sequence[Decimal] | None,
    ss_schedules: Sequence[tuple[int, Decimal]] | None,
    ss_real: Decimal,
    ss_start_year_index: int,
    rental_year1_usd: Decimal,
    tax_grossup: Decimal,
    fallback_initial_wr: Decimal,
) -> tuple[Decimal, Decimal]:
    """Compute `(yr1_net_need, actual_initial_wr)` anchored to actual Year-1 net draw."""
    housing_0 = (
        max(ZERO, ensure_decimal(housing_schedule_nominal[0]))
        if housing_schedule_nominal
        else (mort_nom if mortgage_years_remaining > 0 else ZERO)
    )
    if ss_schedules is not None:
        ss_0 = sum((amt for off, amt in ss_schedules if off <= 0), ZERO)
    else:
        ss_0 = ss_real if ss_start_year_index <= 0 else ZERO

    yr1_net_need = max(ZERO, base_non_mort + housing_0 - ss_0 - rental_year1_usd)
    actual_init_wr = (
        (yr1_net_need * tax_grossup) / port0
        if (port0 > ZERO and yr1_net_need > ZERO)
        else fallback_initial_wr
    )
    return yr1_net_need, actual_init_wr


def compute_weighted_allocation_from_config(
    cfg: CentsibilityConfig,
    *,
    initial_balances: Mapping[str, Decimal] | None = None,
    initial_lots: tuple[TaxableLotState, ...] | None = None,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Compute balance-weighted (us_equity, intl_equity, bonds, cash_treasury) from `cfg.accounts`.

    Falls back to equal account weights if balances are not supplied, or 55/20/20/5 if empty.
    """
    if not cfg.accounts:
        return Decimal("0.55"), Decimal("0.20"), Decimal("0.20"), Decimal("0.05")

    bal_map = dict(initial_balances) if initial_balances else {}
    if initial_lots:
        taxable_accts = [a for a in cfg.accounts if a.tax_bucket is TaxBucket.TAXABLE_BROKERAGE]
        if taxable_accts:
            lot_total = sum((lot.market_value for lot in initial_lots), ZERO)
            existing_tax_sum = sum(
                (max(ZERO, bal_map.get(a.id, ZERO)) for a in taxable_accts), ZERO
            )
            if existing_tax_sum > ZERO:
                for a in taxable_accts:
                    bal_map[a.id] = lot_total * (
                        max(ZERO, bal_map.get(a.id, ZERO)) / existing_tax_sum
                    )
            else:
                share = lot_total / Decimal(len(taxable_accts))
                for a in taxable_accts:
                    bal_map[a.id] = share

    total_bal = sum(
        (max(ZERO, ensure_decimal(bal_map.get(a.id, ZERO))) for a in cfg.accounts), ZERO
    )
    w_us = ZERO
    w_intl = ZERO
    w_bond = ZERO
    w_cash = ZERO

    for acct in cfg.accounts:
        if total_bal > ZERO:
            acct_w = max(ZERO, ensure_decimal(bal_map.get(acct.id, ZERO))) / total_bal
        else:
            acct_w = ONE / Decimal(len(cfg.accounts))
        weights = acct.asset_class_weights
        w_us += acct_w * weights.get("us_equity", ZERO)
        w_intl += acct_w * weights.get("intl_equity", ZERO)
        w_bond += acct_w * weights.get("bonds", ZERO)
        w_cash += acct_w * weights.get("cash_treasury", ZERO)

    w_sum = w_us + w_intl + w_bond + w_cash
    if w_sum <= ZERO:
        return Decimal("0.55"), Decimal("0.20"), Decimal("0.20"), Decimal("0.05")
    return (
        (w_us / w_sum).quantize(_WEIGHT_QUANT, rounding=ROUND_HALF_UP),
        (w_intl / w_sum).quantize(_WEIGHT_QUANT, rounding=ROUND_HALF_UP),
        (w_bond / w_sum).quantize(_WEIGHT_QUANT, rounding=ROUND_HALF_UP),
        (w_cash / w_sum).quantize(_WEIGHT_QUANT, rounding=ROUND_HALF_UP),
    )


def compute_ss_schedules_from_config(cfg: CentsibilityConfig) -> tuple[tuple[int, Decimal], ...]:
    """Build per-member (start_year_index, annual_real_ss_with_claiming_multiplier) tuples."""
    start_yr = cfg.simulation_assumptions.start_year
    schedules: list[tuple[int, Decimal]] = []
    for member in cfg.household.members:
        if not member.social_security.eligible or member.social_security.pia_monthly_usd <= ZERO:
            continue
        mult = compute_ss_claiming_multiplier(member.social_security.claiming_age)
        annual_real = quantize_cents(member.social_security.pia_monthly_usd * TWELVE * mult)
        offset = max(0, (member.birth_date.year + member.social_security.claiming_age) - start_yr)
        schedules.append((offset, annual_real))
    return tuple(schedules)
