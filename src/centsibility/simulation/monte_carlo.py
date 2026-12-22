"""10,000-path vectorized NumPy Monte Carlo engine with Guyton-Klinger guardrails & FX volatility.

Precision boundary:
- All accounting, tax, real-estate, ACA, and deterministic audit ledger modules use exact Decimal.
- IEEE-754 `float64` is confined strictly inside this vectorized matrix kernel for high-speed
  (10,000 x 40-year < 1s) simulation, converting all reported outputs cleanly back to `Decimal`.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

import numpy as np

from centsibility.config import CentsibilityConfig, FilingStatus, GuardrailsConfig
from centsibility.domain.liquidity_gate import TaxableLotState
from centsibility.money import ONE, TWELVE, ZERO, ensure_decimal, quantize_cents
from centsibility.simulation.common import (
    compute_ss_schedules_from_config,
    compute_tax_grossup,
    compute_weighted_allocation_from_config,
    compute_year1_anchor_withdrawal_rate,
    default_guardrails,
    split_initial_spending_and_floor,
)

# Realistic cross-asset correlation matrix: [us_equity, intl_equity, bonds, cpi, fx_shock]
DEFAULT_CORRELATION_MATRIX = np.array(
    [
        [1.00, 0.80, 0.15, -0.10, 0.10],  # us_equity
        [0.80, 1.00, 0.15, -0.10, 0.25],  # intl_equity
        [0.15, 0.15, 1.00, -0.25, 0.05],  # bonds
        [-0.10, -0.10, -0.25, 1.00, -0.10],  # cpi
        [0.10, 0.25, 0.05, -0.10, 1.00],  # fx_shock
    ],
    dtype=np.float64,
)


@dataclass(frozen=True)
class YearlyPercentileRow:
    year: int
    p10_real_usd: Decimal
    p25_real_usd: Decimal
    p50_real_usd: Decimal
    p75_real_usd: Decimal
    p90_real_usd: Decimal
    survival_rate: Decimal
    p50_real_home_equity_usd: Decimal = ZERO
    p50_real_net_worth_usd: Decimal = ZERO


@dataclass(frozen=True)
class MonteCarloResult:
    paths: int
    horizon_years: int
    seed: int
    fx_volatility_enabled: bool
    guardrails_enabled: bool
    success_rate: Decimal
    p5_ending_real_usd: Decimal
    p10_ending_real_usd: Decimal
    p25_ending_real_usd: Decimal
    p50_ending_real_usd: Decimal
    p75_ending_real_usd: Decimal
    p90_ending_real_usd: Decimal
    pct_paths_with_guardrail_cut: Decimal
    avg_guardrail_cuts_per_path: Decimal
    foreign_rental_usd_cf_std_dev: Decimal
    yearly_percentiles: tuple[YearlyPercentileRow, ...]
    p50_ending_real_home_equity_usd: Decimal = ZERO
    p50_ending_real_net_worth_usd: Decimal = ZERO
    sell_home_year: int | None = None
    est_home_sale_net_proceeds_usd: Decimal = ZERO
    est_home_sale_tax_usd: Decimal = ZERO


@dataclass(frozen=True)
class HomeSaleMcScenarioSummary:
    """Comparison row for Keep Home vs. Selling Primary Home in year Y."""

    label: str
    sell_home_year: int | None
    est_sale_net_proceeds_usd: Decimal
    est_sale_tax_usd: Decimal
    success_rate: Decimal
    p10_ending_real_portfolio_usd: Decimal
    p50_ending_real_portfolio_usd: Decimal
    p50_ending_real_home_equity_usd: Decimal
    p50_ending_real_net_worth_usd: Decimal


def _to_dec(val: float) -> Decimal:
    return quantize_cents(Decimal(f"{val:.4f}"))


def run_monte_carlo(
    *,
    initial_portfolio_usd: Decimal,
    initial_annual_spending_usd: Decimal,
    essential_floor_usd: Decimal,
    start_year: int = 2027,
    horizon_years: int = 40,
    paths: int = 10_000,
    seed: int = 42,
    us_equity_weight: Decimal = Decimal("0.55"),
    intl_equity_weight: Decimal = Decimal("0.20"),
    bonds_weight: Decimal = Decimal("0.20"),
    cash_weight: Decimal = Decimal("0.05"),
    expected_returns: dict[str, Decimal] | None = None,
    volatilities: dict[str, Decimal] | None = None,
    cpi_mean: Decimal = Decimal("0.025"),
    annual_ss_real_usd: Decimal = ZERO,
    ss_start_year_index: int = 18,
    ss_schedules: tuple[tuple[int, Decimal], ...] | None = None,
    fixed_nominal_mortgage_annual_usd: Decimal = ZERO,
    mortgage_years_remaining: int = 0,
    housing_schedule_nominal: tuple[Decimal, ...] | None = None,
    non_housing_spending_schedule_real: tuple[Decimal, ...] | None = None,
    initial_home_value_usd: Decimal = ZERO,
    home_purchase_price_usd: Decimal = ZERO,
    home_capital_improvements_usd: Decimal = ZERO,
    home_appreciation_annual: Decimal | None = None,
    initial_mortgage_debt_usd: Decimal = ZERO,
    mortgage_balance_schedule: tuple[Decimal, ...] | None = None,
    sell_home_year: int | None = None,
    selling_cost_pct: Decimal = Decimal("0.06"),
    post_sale_monthly_housing_usd: Decimal = ZERO,
    sec121_exclusion_usd: Decimal = Decimal("500000.00"),
    home_sale_cap_gains_tax_rate: Decimal = Decimal("0.28"),
    foreign_rental_annual_net_native: Decimal = ZERO,
    foreign_rental_native_schedule: tuple[Decimal, ...] | None = None,
    fx_spot_usd_per_native: Decimal = Decimal("1.08"),
    fx_annual_drift: Decimal = ZERO,
    fx_annual_volatility: Decimal = Decimal("0.08"),
    enable_fx_volatility: bool = True,
    effective_tax_rate: Decimal = Decimal("0.12"),
    guardrails: GuardrailsConfig | None = None,
    enable_guardrails: bool = True,
) -> MonteCarloResult:
    """Run vectorized correlated Monte Carlo across `paths` x `horizon_years`."""
    port0 = float(ensure_decimal(initial_portfolio_usd))
    ss_real = float(max(ZERO, ensure_decimal(annual_ss_real_usd)))
    mort_nom = float(max(ZERO, ensure_decimal(fixed_nominal_mortgage_annual_usd)))
    rental_native = float(ensure_decimal(foreign_rental_annual_net_native))
    rental_native_sched = (
        [float(ensure_decimal(v)) for v in foreign_rental_native_schedule]
        if foreign_rental_native_schedule
        else None
    )
    fx0 = float(ensure_decimal(fx_spot_usd_per_native))
    fx_drift = float(ensure_decimal(fx_annual_drift))
    fx_vol = float(ensure_decimal(fx_annual_volatility)) if enable_fx_volatility else 0.0
    tax_grossup_dec = compute_tax_grossup(effective_tax_rate)
    tax_grossup = float(tax_grossup_dec)

    housing_sched = (
        [float(max(ZERO, ensure_decimal(v))) for v in housing_schedule_nominal]
        if housing_schedule_nominal
        else None
    )
    non_house_real_sched = (
        [float(max(ZERO, ensure_decimal(v))) for v in non_housing_spending_schedule_real]
        if non_housing_spending_schedule_real
        else None
    )
    debt_sched = (
        [float(max(ZERO, ensure_decimal(v))) for v in mortgage_balance_schedule]
        if mortgage_balance_schedule
        else None
    )
    home_val = float(max(ZERO, ensure_decimal(initial_home_value_usd)))
    purchase_px = float(max(ZERO, ensure_decimal(home_purchase_price_usd)))
    cap_imp = float(max(ZERO, ensure_decimal(home_capital_improvements_usd)))
    start_debt = float(max(ZERO, ensure_decimal(initial_mortgage_debt_usd)))
    sell_cost_rate = float(max(ZERO, ensure_decimal(selling_cost_pct)))
    post_sale_annual = float(max(ZERO, ensure_decimal(post_sale_monthly_housing_usd))) * 12.0
    sec121 = float(max(ZERO, ensure_decimal(sec121_exclusion_usd)))
    cg_rate = float(max(ZERO, ensure_decimal(home_sale_cap_gains_tax_rate)))

    w_us = float(ensure_decimal(us_equity_weight))
    w_intl = float(ensure_decimal(intl_equity_weight))
    w_bond = float(ensure_decimal(bonds_weight))
    w_cash = float(ensure_decimal(cash_weight))

    rets = expected_returns or {
        "us_equity": Decimal("0.075"),
        "intl_equity": Decimal("0.070"),
        "bonds": Decimal("0.042"),
        "cash_treasury": Decimal("0.035"),
    }
    vols = volatilities or {
        "us_equity": Decimal("0.16"),
        "intl_equity": Decimal("0.18"),
        "bonds": Decimal("0.06"),
        "cpi": Decimal("0.015"),
    }

    mu_us = float(rets.get("us_equity", Decimal("0.075")))
    mu_intl = float(rets.get("intl_equity", Decimal("0.070")))
    mu_bond = float(rets.get("bonds", Decimal("0.042")))
    mu_cash = float(rets.get("cash_treasury", Decimal("0.035")))
    mu_cpi = float(ensure_decimal(cpi_mean))
    home_appr = (
        float(ensure_decimal(home_appreciation_annual))
        if home_appreciation_annual is not None
        else mu_cpi
    )

    sd_us = float(vols.get("us_equity", Decimal("0.16")))
    sd_intl = float(vols.get("intl_equity", Decimal("0.18")))
    sd_bond = float(vols.get("bonds", Decimal("0.06")))
    sd_cpi = float(vols.get("cpi", Decimal("0.015")))

    gk = guardrails or default_guardrails()
    adj_pct = float(gk.adjustment_pct)
    respect_floor = gk.respect_essential_floor

    rng = np.random.default_rng(seed)
    chol = np.linalg.cholesky(DEFAULT_CORRELATION_MATRIX)
    z_raw = rng.standard_normal(size=(paths, horizon_years, 5))
    z = z_raw @ chol.T

    r_us = np.maximum(-0.95, mu_us + sd_us * z[:, :, 0])
    r_intl = np.maximum(-0.95, mu_intl + sd_intl * z[:, :, 1])
    r_bond = np.maximum(-0.95, mu_bond + sd_bond * z[:, :, 2])
    r_port = w_us * r_us + w_intl * r_intl + w_bond * r_bond + w_cash * mu_cash

    cpi_mat = np.clip(mu_cpi + sd_cpi * z[:, :, 3], -0.05, 0.20)

    if fx_vol > 0.0:
        log_fx_steps = (fx_drift - 0.5 * fx_vol * fx_vol) + fx_vol * z[:, :, 4]
        fx_mat = fx0 * np.exp(np.cumsum(log_fx_steps, axis=1))
    else:
        years_idx = np.arange(1, horizon_years + 1, dtype=np.float64)[None, :]
        fx_mat = np.broadcast_to(fx0 * ((1.0 + fx_drift) ** years_idx), (paths, horizon_years))

    portfolio = np.full(paths, port0, dtype=np.float64)
    # H3: Track irreversible depletion so home sale proceeds never revive bankrupt paths
    ever_depleted = portfolio <= 0.0
    cum_cpi_start = np.ones(paths, dtype=np.float64)
    cum_cpi_end = np.ones(paths, dtype=np.float64)

    # Keep housing strictly separate from CPI-inflated non-housing spending & floor
    base_non_mort_dec, non_mort_floor0_dec = split_initial_spending_and_floor(
        spend0=ensure_decimal(initial_annual_spending_usd),
        floor0=ensure_decimal(essential_floor_usd),
        mort_nom=max(ZERO, ensure_decimal(fixed_nominal_mortgage_annual_usd)),
        non_housing_spending_schedule_real=non_housing_spending_schedule_real,
        housing_schedule_nominal=housing_schedule_nominal,
    )
    base_non_mort = float(base_non_mort_dec)
    non_mort_floor0 = float(non_mort_floor0_dec)

    # H2: Anchor Guyton-Klinger guardrails to actual Year-1 net withdrawal rate (not static 4%)
    rental_y1_native = (
        ensure_decimal(foreign_rental_native_schedule[0])
        if foreign_rental_native_schedule
        else ensure_decimal(foreign_rental_annual_net_native)
    )
    yr1_net_need_dec, actual_init_wr_dec = compute_year1_anchor_withdrawal_rate(
        port0=ensure_decimal(initial_portfolio_usd),
        base_non_mort=base_non_mort_dec,
        mort_nom=max(ZERO, ensure_decimal(fixed_nominal_mortgage_annual_usd)),
        mortgage_years_remaining=mortgage_years_remaining,
        housing_schedule_nominal=housing_schedule_nominal,
        ss_schedules=ss_schedules,
        ss_real=max(ZERO, ensure_decimal(annual_ss_real_usd)),
        ss_start_year_index=ss_start_year_index,
        rental_year1_usd=rental_y1_native * ensure_decimal(fx_spot_usd_per_native),
        tax_grossup=tax_grossup_dec,
        fallback_initial_wr=gk.initial_withdrawal_rate,
    )
    yr1_net_need = float(yr1_net_need_dec)
    init_wr = float(actual_init_wr_dec)
    upper_wr = init_wr * float(gk.upper_guardrail_factor)
    lower_wr = init_wr * float(gk.lower_guardrail_factor)

    gk_scale = np.ones(paths, dtype=np.float64)
    prior_net_draw = np.full(paths, yr1_net_need * tax_grossup, dtype=np.float64)
    prior_ret = np.zeros(paths, dtype=np.float64)
    cuts_count = np.zeros(paths, dtype=np.int32)
    rental_cf_usd_tracker = np.zeros((paths, horizon_years), dtype=np.float64)

    home_sold = False
    est_sale_net_proceeds = 0.0
    est_sale_tax = 0.0
    last_real_home_eq = np.zeros(paths, dtype=np.float64)
    yearly_rows: list[YearlyPercentileRow] = []

    has_any_rental = (
        any(abs(v) > 0.0 for v in rental_native_sched)
        if rental_native_sched is not None
        else (rental_native != 0.0)
    )

    for t in range(horizon_years):
        if t > 0:
            cum_cpi_start = cum_cpi_end.copy()
        cum_cpi_end = cum_cpi_start * (1.0 + cpi_mat[:, t])

        cal_year = start_year + t
        debt_start_t = (
            start_debt
            if t == 0
            else (debt_sched[min(t - 1, len(debt_sched) - 1)] if debt_sched else 0.0)
        )
        debt_end_t = debt_sched[min(t, len(debt_sched) - 1)] if debt_sched else 0.0

        # Optional primary home sale at start of `sell_home_year` (never revives depleted paths)
        if (
            sell_home_year is not None
            and cal_year == sell_home_year
            and not home_sold
            and home_val > 0.0
        ):
            net_sale_px = max(0.0, home_val * (1.0 - sell_cost_rate))
            raw_gain = max(0.0, net_sale_px - purchase_px - cap_imp)
            taxable_gain = max(0.0, raw_gain - sec121)
            est_sale_tax = taxable_gain * cg_rate
            est_sale_net_proceeds = max(0.0, net_sale_px - debt_start_t - est_sale_tax)
            portfolio = np.where(ever_depleted, 0.0, portfolio + est_sale_net_proceeds)
            home_sold = True
            home_val = 0.0

        if home_sold:
            housing_t = post_sale_annual * cum_cpi_start
        elif housing_sched is not None:
            housing_t = np.full(
                paths, housing_sched[min(t, len(housing_sched) - 1)], dtype=np.float64
            )
        else:
            mort_scalar = mort_nom if t < mortgage_years_remaining else 0.0
            housing_t = np.full(paths, mort_scalar, dtype=np.float64)

        if ss_schedules is not None:
            ss_real_t = sum(float(amt) for off, amt in ss_schedules if t >= off)
            ss_t = (
                ss_real_t * cum_cpi_start
                if ss_real_t > 0.0
                else np.zeros(paths, dtype=np.float64)
            )
        else:
            ss_t = (
                ss_real * cum_cpi_start
                if t >= ss_start_year_index
                else np.zeros(paths, dtype=np.float64)
            )

        if rental_native_sched is not None:
            r_nat_t = rental_native_sched[min(t, len(rental_native_sched) - 1)]
            rental_usd_t = r_nat_t * fx_mat[:, t]
        else:
            rental_usd_t = rental_native * ((1.02) ** t) * fx_mat[:, t]
        rental_cf_usd_tracker[:, t] = rental_usd_t

        sched_non_mort_real = (
            non_house_real_sched[min(t, len(non_house_real_sched) - 1)]
            if non_house_real_sched is not None
            else base_non_mort
        )
        real_floor_nom = non_mort_floor0 * cum_cpi_start + housing_t
        alive = (~ever_depleted) & (portfolio > 0.0)

        if t == 0:
            non_mort_spend = np.full(paths, sched_non_mort_real, dtype=np.float64)
        elif enable_guardrails:
            capped_cpi = np.clip(cpi_mat[:, t], 0.0, 0.06)
            safe_port = np.where(alive, portfolio, 1.0)
            # H2: Evaluate WR on net portfolio draw (after SS & rental offsets), not gross spending
            pre_wr = prior_net_draw / safe_port
            freeze = (prior_ret < 0.0) & (pre_wr > init_wr)
            proposed_non_mort = sched_non_mort_real * cum_cpi_start * gk_scale
            # Dampen CPI jump on freeze years
            proposed_non_mort = np.where(
                freeze,
                proposed_non_mort / (1.0 + np.maximum(0.0, cpi_mat[:, t])),
                proposed_non_mort * (1.0 + capped_cpi) / (1.0 + cpi_mat[:, t]),
            )
            proposed_total = proposed_non_mort + housing_t
            proposed_net_draw = np.maximum(0.0, proposed_total - ss_t - rental_usd_t) * tax_grossup

            wr = proposed_net_draw / safe_port
            cut_mask = alive & (wr > upper_wr)
            raise_mask = alive & (wr < lower_wr)

            gk_scale = np.where(cut_mask, gk_scale * (1.0 - adj_pct), gk_scale)
            gk_scale = np.where(raise_mask, gk_scale * (1.0 + adj_pct), gk_scale)
            proposed_non_mort = np.where(
                cut_mask, proposed_non_mort * (1.0 - adj_pct), proposed_non_mort
            )
            proposed_non_mort = np.where(
                raise_mask, proposed_non_mort * (1.0 + adj_pct), proposed_non_mort
            )
            cuts_count += cut_mask.astype(np.int32)
            non_mort_spend = proposed_non_mort
        else:
            non_mort_spend = sched_non_mort_real * cum_cpi_start

        total_spend_nom = non_mort_spend + housing_t
        if respect_floor:
            total_spend_nom = np.maximum(total_spend_nom, real_floor_nom)

        net_need = np.maximum(0.0, total_spend_nom - ss_t - rental_usd_t)
        gross_withdrawal = net_need * tax_grossup

        after_draw = portfolio - gross_withdrawal
        newly_depleted = after_draw <= 0.0
        ever_depleted = ever_depleted | newly_depleted
        portfolio = np.where(ever_depleted, 0.0, after_draw * (1.0 + r_port[:, t]))
        prior_net_draw = gross_withdrawal
        prior_ret = r_port[:, t]

        if not home_sold and home_val > 0.0:
            home_val = home_val * (1.0 + home_appr)
            home_eq_nom = max(0.0, home_val - debt_end_t)
        else:
            home_eq_nom = 0.0

        # Deflate end-of-year values by all (t+1) years of CPI (fixes N-1 off-by-one)
        real_port = portfolio / cum_cpi_end
        real_home_eq = home_eq_nom / cum_cpi_end
        real_nw = real_port + real_home_eq
        last_real_home_eq = real_home_eq

        p10, p25, p50, p75, p90 = np.percentile(real_port, [10, 25, 50, 75, 90])
        p50_he = float(np.percentile(real_home_eq, 50))
        p50_nw = float(np.percentile(real_nw, 50))
        surv = float(np.mean(~ever_depleted))
        yearly_rows.append(
            YearlyPercentileRow(
                year=cal_year,
                p10_real_usd=_to_dec(float(p10)),
                p25_real_usd=_to_dec(float(p25)),
                p50_real_usd=_to_dec(float(p50)),
                p75_real_usd=_to_dec(float(p75)),
                p90_real_usd=_to_dec(float(p90)),
                survival_rate=Decimal(f"{surv:.4f}"),
                p50_real_home_equity_usd=_to_dec(p50_he),
                p50_real_net_worth_usd=_to_dec(p50_nw),
            )
        )

    ending_real = portfolio / cum_cpi_end
    ending_real_nw = ending_real + last_real_home_eq
    p5, p10, p25, p50, p75, p90 = np.percentile(ending_real, [5, 10, 25, 50, 75, 90])
    p50_end_he = float(np.percentile(last_real_home_eq, 50))
    p50_end_nw = float(np.percentile(ending_real_nw, 50))
    success_rate = float(np.mean(~ever_depleted))
    pct_cut = float(np.mean(cuts_count > 0))
    avg_cuts = float(np.mean(cuts_count))
    rental_std = float(np.std(rental_cf_usd_tracker[:, -1])) if has_any_rental else 0.0

    return MonteCarloResult(
        paths=paths,
        horizon_years=horizon_years,
        seed=seed,
        fx_volatility_enabled=enable_fx_volatility,
        guardrails_enabled=enable_guardrails,
        success_rate=Decimal(f"{success_rate:.4f}"),
        p5_ending_real_usd=_to_dec(float(p5)),
        p10_ending_real_usd=_to_dec(float(p10)),
        p25_ending_real_usd=_to_dec(float(p25)),
        p50_ending_real_usd=_to_dec(float(p50)),
        p75_ending_real_usd=_to_dec(float(p75)),
        p90_ending_real_usd=_to_dec(float(p90)),
        pct_paths_with_guardrail_cut=Decimal(f"{pct_cut:.4f}"),
        avg_guardrail_cuts_per_path=Decimal(f"{avg_cuts:.2f}"),
        foreign_rental_usd_cf_std_dev=_to_dec(rental_std),
        yearly_percentiles=tuple(yearly_rows),
        p50_ending_real_home_equity_usd=_to_dec(p50_end_he),
        p50_ending_real_net_worth_usd=_to_dec(p50_end_nw),
        sell_home_year=sell_home_year,
        est_home_sale_net_proceeds_usd=_to_dec(est_sale_net_proceeds),
        est_home_sale_tax_usd=_to_dec(est_sale_tax),
    )


def _build_aggregate_rental_native_schedule(
    cfg: CentsibilityConfig, horizon_years: int
) -> tuple[tuple[Decimal, ...] | None, Decimal, Decimal, Decimal]:
    """Build combined native-equivalent rental net CF schedule across all properties."""
    if not cfg.foreign_rental_properties:
        return None, Decimal("1.08"), ZERO, Decimal("0.08")

    ref = cfg.foreign_rental_properties[0]
    fx_spot = ref.fx_assumptions.spot_usd_per_native
    fx_drift = ref.fx_assumptions.annual_drift
    fx_vol = ref.fx_assumptions.annual_volatility
    start_yr = cfg.simulation_assumptions.start_year

    sched: list[Decimal] = []
    for t in range(horizon_years):
        yr = start_yr + t
        total_equiv_native = ZERO
        for r in cfg.foreign_rental_properties:
            rent_t = (
                r.operations.monthly_gross_rent_native
                * Decimal(12)
                * (ONE - r.operations.vacancy_rate)
                * ((ONE + r.operations.rent_inflation_native) ** t)
            )
            opex_t = r.operations.annual_opex_native * (
                (ONE + r.operations.opex_inflation_native) ** t
            )
            pi_t = (
                r.mortgage.monthly_pi_native * Decimal(12)
                if yr <= r.mortgage.payoff_date.year and r.mortgage.current_balance_native > ZERO
                else ZERO
            )
            est_tax_base = max(ZERO, rent_t - opex_t - pi_t * Decimal("0.5"))
            ftax_t = est_tax_base * r.operations.foreign_income_tax_effective_rate
            net_native = rent_t - pi_t - opex_t - ftax_t
            # Convert to reference native units using spot ratio so FX shocks scale cleanly
            if fx_spot > ZERO:
                equiv = net_native * (r.fx_assumptions.spot_usd_per_native / fx_spot)
            else:
                equiv = net_native
            total_equiv_native += equiv
        sched.append(quantize_cents(total_equiv_native))
    return tuple(sched), fx_spot, fx_drift, fx_vol


def run_monte_carlo_from_config(
    cfg: CentsibilityConfig,
    *,
    initial_portfolio_usd: Decimal,
    initial_annual_spending_usd: Decimal,
    essential_floor_usd: Decimal,
    horizon_years: int = 40,
    enable_fx_volatility_override: bool | None = None,
    housing_schedule_nominal: tuple[Decimal, ...] | None = None,
    non_housing_spending_schedule_real: tuple[Decimal, ...] | None = None,
    mortgage_balance_schedule: tuple[Decimal, ...] | None = None,
    sell_home_year: int | None = None,
    selling_cost_pct: Decimal = Decimal("0.06"),
    post_sale_monthly_housing_usd: Decimal = ZERO,
    paths_override: int | None = None,
    initial_balances: Mapping[str, Decimal] | None = None,
    initial_lots: tuple[TaxableLotState, ...] | None = None,
) -> MonteCarloResult:
    """Convenience wrapper extracting Monte Carlo parameters directly from `CentsibilityConfig`."""
    mc = cfg.simulation_assumptions.monte_carlo
    fx_vol_enabled = (
        mc.enable_fx_volatility
        if enable_fx_volatility_override is None
        else enable_fx_volatility_override
    )

    # H1: Compute real balance-weighted asset allocation from user accounts
    w_us, w_intl, w_bond, w_cash = compute_weighted_allocation_from_config(
        cfg, initial_balances=initial_balances, initial_lots=initial_lots
    )

    rental_sched, fx_spot, fx_drift, fx_vol = _build_aggregate_rental_native_schedule(
        cfg, horizon_years
    )

    mort_annual = ZERO
    mort_yrs = 0
    init_home_val = ZERO
    home_purchase_px = ZERO
    home_cap_imp = ZERO
    home_appr: Decimal | None = None
    init_debt = ZERO
    if cfg.primary_residence_ca and cfg.primary_residence_ca.enabled:
        home = cfg.primary_residence_ca
        mort_annual = home.mortgage.monthly_pi_usd * TWELVE
        payoff_yr = home.mortgage.payoff_date.year
        mort_yrs = max(0, payoff_yr - cfg.simulation_assumptions.start_year)
        init_home_val = home.current_market_value_usd
        home_purchase_px = home.purchase_price_usd
        home_cap_imp = home.capital_improvements_usd
        home_appr = home.home_appreciation_annual
        heloc_bal = (
            home.heloc.current_balance_usd if (home.heloc and home.heloc.enabled) else ZERO
        )
        init_debt = quantize_cents(home.mortgage.current_balance_usd + heloc_bal)

    sec121 = (
        Decimal("500000.00")
        if cfg.household.filing_status is FilingStatus.MFJ
        else Decimal("250000.00")
    )

    ss_schedules = compute_ss_schedules_from_config(cfg)

    return run_monte_carlo(
        initial_portfolio_usd=initial_portfolio_usd,
        initial_annual_spending_usd=initial_annual_spending_usd,
        essential_floor_usd=essential_floor_usd,
        start_year=cfg.simulation_assumptions.start_year,
        horizon_years=horizon_years,
        paths=paths_override if paths_override is not None else mc.paths,
        seed=mc.seed,
        us_equity_weight=w_us,
        intl_equity_weight=w_intl,
        bonds_weight=w_bond,
        cash_weight=w_cash,
        expected_returns=cfg.simulation_assumptions.expected_returns_nominal,
        volatilities=mc.volatilities,
        cpi_mean=cfg.simulation_assumptions.cpi_annual,
        ss_schedules=ss_schedules,
        fixed_nominal_mortgage_annual_usd=mort_annual,
        mortgage_years_remaining=mort_yrs,
        housing_schedule_nominal=housing_schedule_nominal,
        non_housing_spending_schedule_real=non_housing_spending_schedule_real,
        initial_home_value_usd=init_home_val,
        home_purchase_price_usd=home_purchase_px,
        home_capital_improvements_usd=home_cap_imp,
        home_appreciation_annual=home_appr,
        initial_mortgage_debt_usd=init_debt,
        mortgage_balance_schedule=mortgage_balance_schedule,
        sell_home_year=sell_home_year,
        selling_cost_pct=selling_cost_pct,
        post_sale_monthly_housing_usd=post_sale_monthly_housing_usd,
        sec121_exclusion_usd=sec121,
        foreign_rental_native_schedule=rental_sched,
        fx_spot_usd_per_native=fx_spot,
        fx_annual_drift=fx_drift,
        fx_annual_volatility=fx_vol,
        enable_fx_volatility=fx_vol_enabled,
        guardrails=cfg.retirement_strategy.guardrails,
    )


def compare_home_sale_mc_scenarios(
    cfg: CentsibilityConfig,
    *,
    initial_portfolio_usd: Decimal,
    initial_annual_spending_usd: Decimal,
    essential_floor_usd: Decimal,
    horizon_years: int = 40,
    enable_fx_volatility_override: bool | None = None,
    housing_schedule_nominal: tuple[Decimal, ...] | None = None,
    non_housing_spending_schedule_real: tuple[Decimal, ...] | None = None,
    mortgage_balance_schedule: tuple[Decimal, ...] | None = None,
    candidate_sell_years: list[int] | None = None,
    selling_cost_pct: Decimal = Decimal("0.06"),
    post_sale_monthly_housing_usd: Decimal = ZERO,
    paths_per_scenario: int | None = None,
    keep_home_result: MonteCarloResult | None = None,
    initial_balances: Mapping[str, Decimal] | None = None,
    initial_lots: tuple[TaxableLotState, ...] | None = None,
) -> tuple[HomeSaleMcScenarioSummary, ...]:
    """Compare Keep Home vs. selling primary residence in candidate years under Monte Carlo."""
    if not (cfg.primary_residence_ca and cfg.primary_residence_ca.enabled):
        return ()

    start_yr = cfg.simulation_assumptions.start_year
    end_yr = start_yr + max(1, horizon_years) - 1
    years = (
        sorted({y for y in candidate_sell_years if start_yr <= y <= end_yr})
        if candidate_sell_years is not None
        else [y for y in (start_yr + 1, start_yr + 3, start_yr + 5, start_yr + 10) if y <= end_yr]
    )

    # Align path count with main MC KPI so "Keep Primary Home" matches the KPI card identically
    n_paths = (
        min(cfg.simulation_assumptions.monte_carlo.paths, max(100, paths_per_scenario))
        if paths_per_scenario is not None
        else cfg.simulation_assumptions.monte_carlo.paths
    )
    scenarios: list[tuple[str, int | None]] = [("Keep Primary Home", None)] + [
        (f"Sell Home in {y}", y) for y in years
    ]
    out: list[HomeSaleMcScenarioSummary] = []
    for label, sell_yr in scenarios:
        if (
            sell_yr is None
            and keep_home_result is not None
            and keep_home_result.sell_home_year is None
        ):
            res = keep_home_result
        else:
            res = run_monte_carlo_from_config(
                cfg,
                initial_portfolio_usd=initial_portfolio_usd,
                initial_annual_spending_usd=initial_annual_spending_usd,
                essential_floor_usd=essential_floor_usd,
                horizon_years=horizon_years,
                enable_fx_volatility_override=enable_fx_volatility_override,
                housing_schedule_nominal=housing_schedule_nominal,
                non_housing_spending_schedule_real=non_housing_spending_schedule_real,
                mortgage_balance_schedule=mortgage_balance_schedule,
                sell_home_year=sell_yr,
                selling_cost_pct=selling_cost_pct,
                post_sale_monthly_housing_usd=post_sale_monthly_housing_usd,
                paths_override=n_paths,
                initial_balances=initial_balances,
                initial_lots=initial_lots,
            )
        out.append(
            HomeSaleMcScenarioSummary(
                label=label,
                sell_home_year=sell_yr,
                est_sale_net_proceeds_usd=res.est_home_sale_net_proceeds_usd,
                est_sale_tax_usd=res.est_home_sale_tax_usd,
                success_rate=res.success_rate,
                p10_ending_real_portfolio_usd=res.p10_ending_real_usd,
                p50_ending_real_portfolio_usd=res.p50_ending_real_usd,
                p50_ending_real_home_equity_usd=res.p50_ending_real_home_equity_usd,
                p50_ending_real_net_worth_usd=res.p50_ending_real_net_worth_usd,
            )
        )
    return tuple(out)
