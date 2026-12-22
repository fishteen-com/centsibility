"""1871+ Shiller rolling historical backtest with Guyton-Klinger guardrails (pure Decimal).

Evaluates every historical rolling cohort (1871 through 2025 - horizon + 1) while strictly
respecting the essential spending floor (`essential_ongoing + housing + healthcare`).
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from centsibility.config import GuardrailsConfig
from centsibility.money import ONE, ZERO, ensure_decimal, quantize_cents
from centsibility.simulation.common import (
    compute_tax_grossup,
    compute_year1_anchor_withdrawal_rate,
    default_guardrails,
    split_initial_spending_and_floor,
)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
MAX_GK_INFLATION_STEP = Decimal("0.06")


@dataclass(frozen=True)
class ShillerYear:
    year: int
    sp500_total_return: Decimal
    bond_10y_return: Decimal
    cpi_inflation: Decimal


@lru_cache(maxsize=2)
def load_shiller_series(path: Path | None = None) -> tuple[ShillerYear, ...]:
    src = path or (DATA_DIR / "shiller_1871.json")
    raw = json.loads(src.read_text(encoding="utf-8"))
    return tuple(
        ShillerYear(
            year=int(item["year"]),
            sp500_total_return=ensure_decimal(item["sp500_total_return"]),
            bond_10y_return=ensure_decimal(item["bond_10y_return"]),
            cpi_inflation=ensure_decimal(item["cpi_inflation"]),
        )
        for item in raw["years"]
    )


@dataclass(frozen=True)
class GuardrailDecision:
    withdrawal_usd: Decimal
    action: str  # "none" | "inflation_freeze" | "capital_preservation_cut" | "prosperity_raise"
    floor_binding: bool


def apply_guyton_klinger_guardrail(
    *,
    current_portfolio_usd: Decimal,
    prior_withdrawal_usd: Decimal,
    essential_floor_usd: Decimal,
    cpi_annual: Decimal,
    prior_portfolio_return: Decimal,
    guardrails: GuardrailsConfig,
    initial_withdrawal_rate_override: Decimal | None = None,
) -> GuardrailDecision:
    """Apply Guyton-Klinger inflation, capital preservation, and prosperity guardrail rules."""
    port = max(ZERO, ensure_decimal(current_portfolio_usd, field_name="current_portfolio_usd"))
    prior_w = max(ZERO, ensure_decimal(prior_withdrawal_usd, field_name="prior_withdrawal_usd"))
    floor = max(ZERO, ensure_decimal(essential_floor_usd, field_name="essential_floor_usd"))
    cpi = ensure_decimal(cpi_annual, field_name="cpi_annual")
    prior_ret = ensure_decimal(prior_portfolio_return, field_name="prior_portfolio_return")

    if port <= ZERO:
        return GuardrailDecision(ZERO, "none", False)

    init_wr = (
        ensure_decimal(initial_withdrawal_rate_override)
        if initial_withdrawal_rate_override is not None
        else guardrails.initial_withdrawal_rate
    )

    # 1. Inflation rule: cap inflation step at 6%; freeze if prior return < 0 & WR > initial WR
    current_wr_pre = prior_w / port
    capped_cpi = min(max(ZERO, cpi), MAX_GK_INFLATION_STEP)
    if prior_ret < ZERO and current_wr_pre > init_wr:
        proposed = prior_w
        action = "inflation_freeze"
    else:
        proposed = quantize_cents(prior_w * (ONE + capped_cpi))
        action = "none"

    # 2. Capital preservation (upper) and prosperity (lower) guardrails
    wr = proposed / port
    upper_trigger = init_wr * guardrails.upper_guardrail_factor
    lower_trigger = init_wr * guardrails.lower_guardrail_factor

    if wr > upper_trigger:
        proposed = quantize_cents(proposed * (ONE - guardrails.adjustment_pct))
        action = "capital_preservation_cut"
    elif wr < lower_trigger:
        proposed = quantize_cents(proposed * (ONE + guardrails.adjustment_pct))
        action = "prosperity_raise"

    # 3. Respect essential spending floor (essential_ongoing + housing + healthcare)
    floor_binding = False
    if guardrails.respect_essential_floor and proposed < floor:
        proposed = quantize_cents(floor)
        floor_binding = True

    return GuardrailDecision(
        withdrawal_usd=quantize_cents(min(proposed, port)),
        action=action,
        floor_binding=floor_binding,
    )


@dataclass(frozen=True)
class CohortOutcome:
    start_year: int
    end_year: int
    survived: bool
    depletion_year_index: int | None
    ending_nominal_portfolio_usd: Decimal
    ending_real_portfolio_usd: Decimal
    min_real_withdrawal_usd: Decimal
    guardrail_cuts_count: int
    guardrail_raises_count: int
    floor_binding_years: int


@dataclass(frozen=True)
class ShillerBacktestResult:
    horizon_years: int
    equity_weight: Decimal
    guardrails_enabled: bool
    cohort_count: int
    survived_count: int
    success_rate: Decimal
    worst_cohort: CohortOutcome
    median_ending_real_portfolio_usd: Decimal
    p10_ending_real_portfolio_usd: Decimal
    cohorts_hitting_essential_floor: int
    avg_guardrail_cuts: Decimal
    cohorts: tuple[CohortOutcome, ...]


def _decimal_percentile(sorted_values: list[Decimal], pct: Decimal) -> Decimal:
    if not sorted_values:
        return ZERO
    idx = int((pct * Decimal(len(sorted_values) - 1)).to_integral_value())
    idx = min(max(idx, 0), len(sorted_values) - 1)
    return quantize_cents(sorted_values[idx])


def run_shiller_backtest(
    *,
    initial_portfolio_usd: Decimal,
    initial_annual_spending_usd: Decimal,
    essential_floor_usd: Decimal,
    horizon_years: int = 30,
    equity_weight: Decimal = Decimal("0.70"),
    annual_ss_real_usd: Decimal = ZERO,
    ss_start_year_index: int = 15,
    ss_schedules: tuple[tuple[int, Decimal], ...] | None = None,
    rental_schedule_real_usd: tuple[Decimal, ...] | None = None,
    fixed_nominal_mortgage_annual_usd: Decimal = ZERO,
    mortgage_years_remaining: int = 0,
    housing_schedule_nominal: tuple[Decimal, ...] | None = None,
    non_housing_spending_schedule_real: tuple[Decimal, ...] | None = None,
    effective_tax_rate: Decimal = Decimal("0.12"),
    guardrails: GuardrailsConfig | None = None,
    enable_guardrails: bool = True,
    series: tuple[ShillerYear, ...] | None = None,
) -> ShillerBacktestResult:
    """Run rolling 1871+ historical cohorts with optional Guyton-Klinger guardrails."""
    data = series or load_shiller_series()
    if horizon_years < 1 or horizon_years > len(data):
        raise ValueError(f"horizon_years must be between 1 and {len(data)}")

    port0 = ensure_decimal(initial_portfolio_usd, field_name="initial_portfolio_usd")
    spend0 = ensure_decimal(initial_annual_spending_usd, field_name="initial_annual_spending_usd")
    floor0 = ensure_decimal(essential_floor_usd, field_name="essential_floor_usd")
    eq_w = ensure_decimal(equity_weight, field_name="equity_weight")
    bond_w = ONE - eq_w
    ss_real = max(ZERO, ensure_decimal(annual_ss_real_usd))
    mort_nom = max(ZERO, ensure_decimal(fixed_nominal_mortgage_annual_usd))
    tax_grossup = compute_tax_grossup(effective_tax_rate)

    # Separate non-housing spending & non-housing floor from nominal housing so housing is NEVER
    # multiplied by historical CPI or double-counted in the essential floor.
    base_non_mort, non_housing_floor0 = split_initial_spending_and_floor(
        spend0=spend0,
        floor0=floor0,
        mort_nom=mort_nom,
        non_housing_spending_schedule_real=non_housing_spending_schedule_real,
        housing_schedule_nominal=housing_schedule_nominal,
    )

    gk = guardrails or default_guardrails()

    # H2: Anchor GK initial withdrawal rate to actual Year-1 net portfolio draw
    rental_0 = (
        ensure_decimal(rental_schedule_real_usd[0])
        if rental_schedule_real_usd
        else ZERO
    )
    yr1_net_need, actual_init_wr = compute_year1_anchor_withdrawal_rate(
        port0=port0,
        base_non_mort=base_non_mort,
        mort_nom=mort_nom,
        mortgage_years_remaining=mortgage_years_remaining,
        housing_schedule_nominal=housing_schedule_nominal,
        ss_schedules=ss_schedules,
        ss_real=ss_real,
        ss_start_year_index=ss_start_year_index,
        rental_year1_usd=rental_0,
        tax_grossup=tax_grossup,
        fallback_initial_wr=gk.initial_withdrawal_rate,
    )

    outcomes: list[CohortOutcome] = []
    max_start = len(data) - horizon_years + 1

    for start_idx in range(max_start):
        window = data[start_idx : start_idx + horizon_years]
        port = port0
        cum_cpi_start = ONE
        cum_cpi_end = ONE
        gk_scale = ONE
        prior_net_draw = quantize_cents(yr1_net_need * tax_grossup)
        prior_ret = ZERO

        depletion_idx: int | None = None
        min_real_w = spend0
        cuts = 0
        raises = 0
        floor_years = 0

        for yr_idx, row in enumerate(window):
            if yr_idx > 0:
                cum_cpi_start = cum_cpi_end
            cum_cpi_end = cum_cpi_start * (ONE + row.cpi_inflation)

            if housing_schedule_nominal is not None and len(housing_schedule_nominal) > 0:
                sched_idx = min(yr_idx, len(housing_schedule_nominal) - 1)
                mort_this_year = max(ZERO, ensure_decimal(housing_schedule_nominal[sched_idx]))
            else:
                mort_this_year = mort_nom if yr_idx < mortgage_years_remaining else ZERO

            if ss_schedules is not None:
                ss_real_yr = sum((amt for off, amt in ss_schedules if yr_idx >= off), ZERO)
                ss_this_year = quantize_cents(ss_real_yr * cum_cpi_start)
            else:
                ss_this_year = (
                    quantize_cents(ss_real * cum_cpi_start)
                    if yr_idx >= ss_start_year_index
                    else ZERO
                )

            if rental_schedule_real_usd is not None and len(rental_schedule_real_usd) > 0:
                r_idx = min(yr_idx, len(rental_schedule_real_usd) - 1)
                rental_this_year = quantize_cents(
                    ensure_decimal(rental_schedule_real_usd[r_idx]) * cum_cpi_start
                )
            else:
                rental_this_year = ZERO

            sched_non_mort_real = (
                max(
                    ZERO,
                    ensure_decimal(
                        non_housing_spending_schedule_real[
                            min(yr_idx, len(non_housing_spending_schedule_real) - 1)
                        ]
                    ),
                )
                if (
                    non_housing_spending_schedule_real is not None
                    and len(non_housing_spending_schedule_real) > 0
                )
                else base_non_mort
            )

            real_floor_nom = quantize_cents(non_housing_floor0 * cum_cpi_start) + mort_this_year

            if port <= ZERO:
                depletion_idx = depletion_idx if depletion_idx is not None else yr_idx
                min_real_w = ZERO
                continue

            if yr_idx == 0:
                non_mort_spend = sched_non_mort_real
                floor_hit = False
            elif enable_guardrails:
                # H2: Compute WR on net portfolio draw after SS & rental offsets
                pre_wr = prior_net_draw / port
                capped_cpi = min(max(ZERO, row.cpi_inflation), MAX_GK_INFLATION_STEP)
                base_scaled = quantize_cents(sched_non_mort_real * cum_cpi_start * gk_scale)
                if prior_ret < ZERO and pre_wr > actual_init_wr:
                    proposed_non_mort = quantize_cents(
                        base_scaled / (ONE + max(ZERO, row.cpi_inflation))
                    )
                else:
                    proposed_non_mort = quantize_cents(
                        base_scaled * (ONE + capped_cpi) / (ONE + row.cpi_inflation)
                    )
                proposed_total = quantize_cents(proposed_non_mort + mort_this_year)
                proposed_net_draw = quantize_cents(
                    max(ZERO, proposed_total - ss_this_year - rental_this_year) * tax_grossup
                )
                wr = proposed_net_draw / port
                upper_trigger = actual_init_wr * gk.upper_guardrail_factor
                lower_trigger = actual_init_wr * gk.lower_guardrail_factor

                if wr > upper_trigger:
                    gk_scale = gk_scale * (ONE - gk.adjustment_pct)
                    proposed_non_mort = quantize_cents(
                        proposed_non_mort * (ONE - gk.adjustment_pct)
                    )
                    cuts += 1
                elif wr < lower_trigger:
                    gk_scale = gk_scale * (ONE + gk.adjustment_pct)
                    proposed_non_mort = quantize_cents(
                        proposed_non_mort * (ONE + gk.adjustment_pct)
                    )
                    raises += 1

                non_mort_spend = proposed_non_mort
                floor_hit = False
            else:
                non_mort_spend = quantize_cents(sched_non_mort_real * cum_cpi_start)
                floor_hit = False

            total_spend_nom = quantize_cents(non_mort_spend + mort_this_year)
            if gk.respect_essential_floor and total_spend_nom < real_floor_nom:
                total_spend_nom = real_floor_nom
                floor_hit = True

            if floor_hit:
                floor_years += 1

            net_need_from_port = max(
                ZERO, quantize_cents(total_spend_nom - ss_this_year - rental_this_year)
            )
            gross_withdrawal = quantize_cents(net_need_from_port * tax_grossup)

            if gross_withdrawal >= port:
                actual_real_spend = quantize_cents(
                    (port / tax_grossup + ss_this_year + rental_this_year) / cum_cpi_start
                )
                min_real_w = min(min_real_w, actual_real_spend)
                port = ZERO
                depletion_idx = yr_idx
                continue

            min_real_w = min(min_real_w, quantize_cents(total_spend_nom / cum_cpi_start))
            prior_net_draw = gross_withdrawal
            port_ret = eq_w * row.sp500_total_return + bond_w * row.bond_10y_return
            port = quantize_cents((port - gross_withdrawal) * (ONE + port_ret))
            prior_ret = port_ret

        # Deflate end-of-horizon portfolio by all N years of CPI (fixes N-1 off-by-one)
        ending_real = quantize_cents(port / cum_cpi_end) if cum_cpi_end > ZERO else ZERO
        outcomes.append(
            CohortOutcome(
                start_year=window[0].year,
                end_year=window[-1].year,
                survived=(depletion_idx is None and port > ZERO),
                depletion_year_index=depletion_idx,
                ending_nominal_portfolio_usd=quantize_cents(port),
                ending_real_portfolio_usd=ending_real,
                min_real_withdrawal_usd=quantize_cents(min_real_w),
                guardrail_cuts_count=cuts,
                guardrail_raises_count=raises,
                floor_binding_years=floor_years,
            )
        )

    survived = sum(1 for o in outcomes if o.survived)
    success_rate = (Decimal(survived) / Decimal(len(outcomes))).quantize(Decimal("0.0001"))
    ending_reals_sorted = sorted(o.ending_real_portfolio_usd for o in outcomes)
    worst = min(outcomes, key=lambda o: (o.ending_real_portfolio_usd, o.start_year))
    avg_cuts = (
        Decimal(sum(o.guardrail_cuts_count for o in outcomes)) / Decimal(len(outcomes))
    ).quantize(Decimal("0.01"))

    return ShillerBacktestResult(
        horizon_years=horizon_years,
        equity_weight=eq_w,
        guardrails_enabled=enable_guardrails,
        cohort_count=len(outcomes),
        survived_count=survived,
        success_rate=success_rate,
        worst_cohort=worst,
        median_ending_real_portfolio_usd=_decimal_percentile(ending_reals_sorted, Decimal("0.50")),
        p10_ending_real_portfolio_usd=_decimal_percentile(ending_reals_sorted, Decimal("0.10")),
        cohorts_hitting_essential_floor=sum(1 for o in outcomes if o.floor_binding_years > 0),
        avg_guardrail_cuts=avg_cuts,
        cohorts=tuple(outcomes),
    )
