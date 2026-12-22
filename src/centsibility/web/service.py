"""Planning orchestration service backed exclusively by the UI-managed SQLite store.

Zero personal data is loaded from `config.yaml`, host CSV directories, or hardcoded fallback
balances/spending. Until the user completes Profile, Accounts, and Spending in the Web UI,
`compute_plan_bundle` returns an explicit incomplete-setup state with no synthetic figures.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from centsibility.config import CentsibilityConfig, LotSelectionStrategy, TaxBucket
from centsibility.money import ZERO, quantize_cents
from centsibility.simulation.common import (
    compute_ss_schedules_from_config,
    compute_weighted_allocation_from_config,
)
from centsibility.simulation.deterministic import (
    DeterministicResult,
    HomeSaleScenario,
    MortgagePayoffComparison,
    compare_mortgage_payoff_scenarios,
    run_deterministic_simulation,
)
from centsibility.simulation.monte_carlo import (
    HomeSaleMcScenarioSummary,
    MonteCarloResult,
    compare_home_sale_mc_scenarios,
    run_monte_carlo_from_config,
)
from centsibility.simulation.shiller_backtest import (
    ShillerBacktestResult,
    run_shiller_backtest,
)
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import SetupProgress

_PLAN_CACHE_MAX_SIZE = 16
_PLAN_CACHE: OrderedDict[tuple[str, str, ScenarioOverrides], PlanBundle] = OrderedDict()
_PLAN_CACHE_LOCK = threading.Lock()


def clear_plan_bundle_cache() -> None:
    """Evict all cached plan bundles (useful in tests or explicit re-run)."""
    with _PLAN_CACHE_LOCK:
        _PLAN_CACHE.clear()


@dataclass(frozen=True)
class ScenarioOverrides:
    enhanced_8_5_cap: bool = False
    primary_payoff_year: int | None = None
    fx_volatility: bool = True
    sell_home_year: int | None = None
    post_sale_monthly_housing_usd: Decimal = ZERO
    selling_cost_pct: Decimal = Decimal("0.06")
    lot_strategy: str | None = None
    cash_buffer_months: int = 0


def resolve_lot_strategy_override(raw: str | None) -> LotSelectionStrategy | None:
    """Map WithdrawalPlanStrategy / LotSelectionStrategy name to simulation LotSelectionStrategy."""
    if not raw:
        return None
    mapping: dict[str, LotSelectionStrategy] = {
        "tax_aca_optimized": LotSelectionStrategy.HIGH_BASIS_FIRST,
        "high_basis_first": LotSelectionStrategy.HIGH_BASIS_FIRST,
        "tax_loss_then_high_basis": LotSelectionStrategy.TAX_LOSS_THEN_HIGH_BASIS,
        "gain_neutral": LotSelectionStrategy.GAIN_NEUTRAL,
        "zero_loss_high_basis": LotSelectionStrategy.ZERO_LOSS_HIGH_BASIS,
        "tax_gain_harvest": LotSelectionStrategy.TAX_GAIN_HARVEST,
        "concentrated_derisk": LotSelectionStrategy.HIGH_BASIS_FIRST,
        "fifo": LotSelectionStrategy.FIFO,
    }
    return mapping.get(raw.strip().lower())


@dataclass(frozen=True)
class PlanBundle:
    data_source_label: str
    setup_progress: SetupProgress | None = None
    config: CentsibilityConfig | None = None
    deterministic: DeterministicResult | None = None
    mortgage_comparison: MortgagePayoffComparison | None = None
    home_sale_comparison: tuple[HomeSaleMcScenarioSummary, ...] = ()
    shiller: ShillerBacktestResult | None = None
    monte_carlo: MonteCarloResult | None = None
    error: str | None = None
    computed_at_utc: str = ""


def compute_plan_bundle(
    scenario: ScenarioOverrides | None = None,
    *,
    db_path: Path | None = None,
    force_recompute: bool = False,
) -> PlanBundle:
    """Load UI-managed data from SQLite and run deterministic, Shiller, and Monte Carlo engines.

    Results are cached in-memory keyed on `(db_path, db_state_fingerprint, scenario)` so navigating
    across planning tabs never re-runs 10,000-path Monte Carlo unnecessarily.
    """
    sc = scenario or ScenarioOverrides()
    store = CentsibilityStore(db_path=db_path)

    try:
        progress = store.get_setup_progress()
    except Exception as exc:
        return PlanBundle(
            data_source_label="Database Unavailable",
            error=f"Unable to open local plan database ({store.db_path}): {exc}",
        )

    if not progress.is_ready_to_simulate:
        return PlanBundle(
            data_source_label="Setup Required",
            setup_progress=progress,
        )

    cache_key = (str(store.db_path.resolve()), store.state_fingerprint(), sc)
    if not force_recompute:
        with _PLAN_CACHE_LOCK:
            cached = _PLAN_CACHE.get(cache_key)
            if cached is not None:
                _PLAN_CACHE.move_to_end(cache_key)
                return cached

    try:
        assembled = store.build_simulation_inputs()
    except Exception as exc:
        return PlanBundle(
            data_source_label="Invalid Plan State",
            setup_progress=progress,
            error=f"Stored plan validation failed: {exc}",
        )

    if assembled is None:
        return PlanBundle(
            data_source_label="Setup Required",
            setup_progress=progress,
        )

    cfg, balances, lots, spending_profile = assembled

    total_starting_port = quantize_cents(sum(balances.values(), ZERO))
    if lots:
        # Replace aggregate taxable balances with exact UI-entered tax-lot market values
        taxable_ids = {a.id for a in cfg.accounts if a.tax_bucket is TaxBucket.TAXABLE_BROKERAGE}
        non_taxable_sum = sum((v for k, v in balances.items() if k not in taxable_ids), ZERO)
        total_starting_port = quantize_cents(
            non_taxable_sum + sum((lot.market_value for lot in lots), ZERO)
        )

    home_sale_sc = (
        HomeSaleScenario(
            sell_year=sc.sell_home_year,
            selling_cost_pct=sc.selling_cost_pct,
            post_sale_monthly_housing_usd=sc.post_sale_monthly_housing_usd,
        )
        if sc.sell_home_year is not None
        else None
    )

    lot_strat_override = resolve_lot_strategy_override(sc.lot_strategy)
    det = run_deterministic_simulation(
        cfg,
        initial_balances=balances,
        initial_lots=lots if lots else None,
        spending_profile=spending_profile,
        primary_payoff_year=sc.primary_payoff_year,
        home_sale=home_sale_sc,
        enhanced_8_5_override=sc.enhanced_8_5_cap,
        lot_strategy_override=lot_strat_override,
        cash_buffer_months=sc.cash_buffer_months,
    )

    # Also build keep-home housing & debt schedules so MC/Shiller never inflate housing by CPI
    det_keep = (
        det
        if home_sale_sc is None
        else run_deterministic_simulation(
            cfg,
            initial_balances=balances,
            initial_lots=lots if lots else None,
            spending_profile=spending_profile,
            primary_payoff_year=sc.primary_payoff_year,
            home_sale=None,
            enhanced_8_5_override=sc.enhanced_8_5_cap,
            lot_strategy_override=lot_strat_override,
            cash_buffer_months=sc.cash_buffer_months,
        )
    )

    mort_comp = (
        compare_mortgage_payoff_scenarios(
            cfg,
            initial_balances=balances,
            initial_lots=lots if lots else None,
            spending_profile=spending_profile,
            enhanced_8_5_override=sc.enhanced_8_5_cap,
            lot_strategy_override=lot_strat_override,
            cash_buffer_months=sc.cash_buffer_months,
        )
        if (cfg.primary_residence_ca and cfg.primary_residence_ca.enabled)
        else None
    )

    first_row = det_keep.rows[0]
    init_spend: Decimal = first_row.total_spending_usd
    # Pass strictly non-housing essential floor & per-year real non-housing spending schedule so
    # work expenses (`ends_at_retirement`) & dated expenses stop cleanly rather than inflating.
    non_housing_essential_floor = quantize_cents(first_row.essential_non_housing_usd)
    housing_sched = tuple(r.primary_housing_outflow_usd for r in det_keep.rows)
    debt_sched = tuple(r.primary_mortgage_balance_usd for r in det_keep.rows)
    non_housing_real_sched = tuple(
        quantize_cents(
            max(ZERO, r.total_spending_usd - r.primary_housing_outflow_usd) / r.inflation_factor
        )
        for r in det_keep.rows
    )
    rental_real_sched = tuple(
        quantize_cents(r.foreign_rental_net_cf_usd / r.inflation_factor)
        for r in det_keep.rows
    )

    # H1: Compute balance-weighted asset allocation from user's configured accounts
    w_us, w_intl, _, _ = compute_weighted_allocation_from_config(
        cfg, initial_balances=balances, initial_lots=lots if lots else None
    )
    shiller_eq_weight = min(Decimal("1.0000"), max(Decimal("0.0000"), w_us + w_intl))
    ss_schedules = compute_ss_schedules_from_config(cfg)

    shiller = run_shiller_backtest(
        initial_portfolio_usd=total_starting_port,
        initial_annual_spending_usd=init_spend,
        essential_floor_usd=non_housing_essential_floor,
        horizon_years=30,
        equity_weight=shiller_eq_weight,
        ss_schedules=ss_schedules,
        rental_schedule_real_usd=rental_real_sched,
        housing_schedule_nominal=housing_sched,
        non_housing_spending_schedule_real=non_housing_real_sched,
        guardrails=cfg.retirement_strategy.guardrails,
        enable_guardrails=True,
    )

    # Align MC horizon with deterministic audit ledger horizon
    mc_horizon = len(det_keep.rows)
    mc = run_monte_carlo_from_config(
        cfg,
        initial_portfolio_usd=total_starting_port,
        initial_annual_spending_usd=init_spend,
        essential_floor_usd=non_housing_essential_floor,
        horizon_years=mc_horizon,
        enable_fx_volatility_override=sc.fx_volatility,
        housing_schedule_nominal=housing_sched[:mc_horizon],
        non_housing_spending_schedule_real=non_housing_real_sched[:mc_horizon],
        mortgage_balance_schedule=debt_sched[:mc_horizon],
        sell_home_year=sc.sell_home_year,
        selling_cost_pct=sc.selling_cost_pct,
        post_sale_monthly_housing_usd=sc.post_sale_monthly_housing_usd,
        initial_balances=balances,
        initial_lots=lots if lots else None,
    )

    start_yr = cfg.simulation_assumptions.start_year
    cand_sell_years = [start_yr + 1, start_yr + 3, start_yr + 5, start_yr + 10]
    if sc.sell_home_year is not None and sc.sell_home_year not in cand_sell_years:
        cand_sell_years.append(sc.sell_home_year)
    home_sale_comp = compare_home_sale_mc_scenarios(
        cfg,
        initial_portfolio_usd=total_starting_port,
        initial_annual_spending_usd=init_spend,
        essential_floor_usd=non_housing_essential_floor,
        horizon_years=mc_horizon,
        enable_fx_volatility_override=sc.fx_volatility,
        housing_schedule_nominal=housing_sched[:mc_horizon],
        non_housing_spending_schedule_real=non_housing_real_sched[:mc_horizon],
        mortgage_balance_schedule=debt_sched[:mc_horizon],
        candidate_sell_years=cand_sell_years,
        selling_cost_pct=sc.selling_cost_pct,
        post_sale_monthly_housing_usd=sc.post_sale_monthly_housing_usd,
        keep_home_result=mc if sc.sell_home_year is None else None,
        initial_balances=balances,
        initial_lots=lots if lots else None,
    )

    bundle = PlanBundle(
        data_source_label="SQLite (UI-Managed)",
        setup_progress=progress,
        config=cfg,
        deterministic=det,
        mortgage_comparison=mort_comp,
        home_sale_comparison=home_sale_comp,
        shiller=shiller,
        monte_carlo=mc,
        computed_at_utc=datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC"),
    )
    with _PLAN_CACHE_LOCK:
        _PLAN_CACHE[cache_key] = bundle
        _PLAN_CACHE.move_to_end(cache_key)
        while len(_PLAN_CACHE) > _PLAN_CACHE_MAX_SIZE:
            _PLAN_CACHE.popitem(last=False)
    return bundle
