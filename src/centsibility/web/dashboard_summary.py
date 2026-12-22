"""Pure-Decimal dashboard view-model builder ("Today -> Next Actions -> Long-Term Health").

Aggregates live SQLite balances, real estate equity (CA primary + estimated foreign rentals),
asset allocation, Year 1 cash-flow breakdown, 18-month cash-buffer withdrawal ticket, Roth
conversion action, ACA MAGI headroom gauge, conditional alerts, and upcoming milestones.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from centsibility.config import CentsibilityConfig, TaxBucket
from centsibility.domain.aca_covered_ca import compute_fpl_usd, load_aca_tables
from centsibility.domain.taxes_us_ca import rmd_start_age
from centsibility.domain.withdrawal_planner import (
    NEAR_LONG_TERM_DAYS,
    CashBufferPlan,
    plan_cash_buffer_withdrawal,
)
from centsibility.ingestion.valuation import one_year_after, term_for
from centsibility.money import HUNDRED, TWELVE, ZERO, quantize_cents
from centsibility.simulation.deterministic import LedgerYearRow
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import UiAccount, UiPosition, UiTaxLot
from centsibility.web.service import PlanBundle, ScenarioOverrides
from centsibility.web.setup.accounts import effective_account_balances

DEFAULT_TARGET_BUFFER_MONTHS = 18
CONCENTRATION_ALERT_THRESHOLD = Decimal("0.15")
HARVEST_LOSS_ALERT_MIN_USD = Decimal("500.00")
MORTGAGE_PAYOFF_ADVANTAGE_MIN_USD = Decimal("10000.00")
STALE_DATA_DAYS = 30

# Broad diversified index funds / money-market cash equivalents excluded from single-stock
# concentration warnings so index investors don't get false alarms.
_DIVERSIFIED_INDEX_SYMBOLS = frozenset(
    {
        "VTI",
        "VOO",
        "VT",
        "VXUS",
        "VTV",
        "VUG",
        "VB",
        "VO",
        "VIG",
        "VYM",
        "BND",
        "BNDX",
        "BSV",
        "BIV",
        "VTSAX",
        "VFIAX",
        "VTIAX",
        "VBTLX",
        "VIGAX",
        "SPY",
        "IVV",
        "ITOT",
        "IXUS",
        "AGG",
        "SCHB",
        "SCHX",
        "SCHF",
        "SCHD",
        "SCHZ",
        "FXAIX",
        "FSKAX",
        "FTIHX",
        "FXNAX",
        "FZROX",
        "FZILX",
        "QQQ",
        "QQQM",
        "SGOV",
        "BIL",
        "SHV",
        "USFR",
        "TFLO",
        "VGSH",
        "SPAXX",
        "VMFXX",
        "SWVXX",
        "FDRXX",
        "SPRXX",
        "CASH",
    }
)

_ASSET_CLASS_META: dict[str, tuple[str, str]] = {
    "us_equity": ("US Equity", "seg-us-eq"),
    "intl_equity": ("Intl Equity", "seg-intl-eq"),
    "bonds": ("Bonds", "seg-bonds"),
    "cash_treasury": ("Cash / Treasury", "seg-cash"),
}


@dataclass(frozen=True)
class BucketSlice:
    key: str
    label: str
    amount_usd: Decimal
    pct_of_total: Decimal
    color_class: str
    note: str = ""
    bar_x: Decimal = ZERO
    bar_width: Decimal = ZERO


def _assign_bar_segments(slices: list[BucketSlice]) -> tuple[BucketSlice, ...]:
    """Compute exact SVG [0, 100] x-offsets and widths (strict CSP-safe, zero inline styles)."""
    cursor = ZERO
    result: list[BucketSlice] = []
    for idx, sl in enumerate(slices):
        raw_w = quantize_cents(sl.pct_of_total * HUNDRED)
        if idx == len(slices) - 1 and slices:
            width = max(ZERO, quantize_cents(HUNDRED - cursor))
        else:
            width = min(max(ZERO, quantize_cents(HUNDRED - cursor)), max(ZERO, raw_w))
        result.append(
            BucketSlice(
                key=sl.key,
                label=sl.label,
                amount_usd=sl.amount_usd,
                pct_of_total=sl.pct_of_total,
                color_class=sl.color_class,
                note=sl.note,
                bar_x=cursor,
                bar_width=width,
            )
        )
        cursor = quantize_cents(cursor + width)
    return tuple(result)


@dataclass(frozen=True)
class DashboardAlert:
    severity: str  # "warn" | "info" | "ok"
    title: str
    detail: str
    href: str
    link_label: str


@dataclass(frozen=True)
class MilestoneItem:
    year: int
    years_away: int
    category: str
    title: str
    detail: str


@dataclass(frozen=True)
class DashboardSummary:
    # Active what-if scenario indicator
    has_active_scenario: bool
    active_scenario_labels: tuple[str, ...]

    # Current state — Hero KPIs
    total_net_worth_usd: Decimal
    total_assets_usd: Decimal
    total_liabilities_usd: Decimal
    investable_portfolio_usd: Decimal
    liquid_portfolio_usd: Decimal
    retirement_portfolio_usd: Decimal
    primary_home_value_usd: Decimal
    primary_mortgage_balance_usd: Decimal
    primary_heloc_balance_usd: Decimal
    primary_home_equity_usd: Decimal
    foreign_rental_value_usd: Decimal
    foreign_rental_debt_usd: Decimal
    foreign_rental_equity_usd: Decimal
    foreign_rental_count: int

    # Cash runway
    cash_buffer_usd: Decimal
    monthly_spending_usd: Decimal
    cash_runway_months: Decimal
    target_buffer_months: int
    cash_status: str  # "ok" | "warn" | "err"

    # Year 1 cash flow snapshot
    year1_year: int
    year1_essential_living_usd: Decimal
    year1_discretionary_living_usd: Decimal
    year1_work_expenses_usd: Decimal
    year1_dated_expenses_usd: Decimal
    year1_primary_housing_usd: Decimal
    year1_neg_rental_cf_usd: Decimal
    year1_total_spending_usd: Decimal
    year1_taxes_usd: Decimal
    year1_aca_irmaa_usd: Decimal
    year1_total_outflows_usd: Decimal
    year1_monthly_spending_usd: Decimal
    year1_monthly_outflows_usd: Decimal

    year1_fixed_inflows_usd: Decimal
    year1_draw_cash_usd: Decimal
    year1_draw_taxable_usd: Decimal
    year1_draw_traditional_usd: Decimal
    year1_draw_roth_hsa_usd: Decimal
    year1_discretionary_withdrawals_usd: Decimal
    year1_total_withdrawals_usd: Decimal
    year1_shortfall_usd: Decimal
    year1_implied_wr_pct: Decimal

    # Plan health verdict
    plan_verdict_label: str
    plan_verdict_tone: str  # "ok" | "warn" | "err"

    # Asset & allocation breakdown
    net_worth_buckets: tuple[BucketSlice, ...]
    allocation_slices: tuple[BucketSlice, ...]

    # Next steps
    withdrawal_plan: CashBufferPlan
    withdrawal_needed: bool
    withdrawal_lot_count: int

    roth_ladder_enabled: bool
    roth_conversion_usd: Decimal
    roth_conversion_limiter: str

    aca_pre65_active: bool
    aca_magi_usd: Decimal
    aca_fpl_ratio: Decimal
    aca_target_ceiling_usd: Decimal
    aca_cliff_400_usd: Decimal
    aca_headroom_to_target_usd: Decimal
    aca_headroom_to_cliff_usd: Decimal
    aca_hit_cliff: bool
    aca_bar_pct: Decimal
    aca_target_marker_pct: Decimal
    aca_net_premium_usd: Decimal
    aca_ptc_subsidy_usd: Decimal

    # Conditional alerts & milestones
    alerts: tuple[DashboardAlert, ...]
    milestones: tuple[MilestoneItem, ...]

    # Data freshness
    last_updated_date: str | None
    days_since_update: int | None
    is_stale: bool


def _scenario_labels(scenario: ScenarioOverrides) -> tuple[str, ...]:
    labels: list[str] = []
    if scenario.enhanced_8_5_cap:
        labels.append("Enhanced 8.5% ACA Cap")
    if scenario.primary_payoff_year is not None:
        labels.append(f"Early Mortgage Payoff {scenario.primary_payoff_year}")
    if scenario.sell_home_year is not None:
        labels.append(f"Sell Primary Home {scenario.sell_home_year}")
    if not scenario.fx_volatility:
        labels.append("Deterministic FX")
    return tuple(labels)


def _pct_share(part: Decimal, total: Decimal) -> Decimal:
    if total <= ZERO or part <= ZERO:
        return ZERO
    return (part / total).quantize(Decimal("0.0001"))


def _format_pct_bar(ratio: Decimal) -> Decimal:
    """Convert a [0, 1+] ratio into a clamped [0, 100] percentage for CSS width."""
    if ratio <= ZERO:
        return ZERO
    return min(HUNDRED, quantize_cents(ratio * HUNDRED))


def _collect_alerts(
    *,
    bundle: PlanBundle,
    lots: list[UiTaxLot],
    positions: list[UiPosition],
    investable_total: Decimal,
    as_of: date,
) -> tuple[DashboardAlert, ...]:
    alerts: list[DashboardAlert] = []
    cfg = bundle.config
    assert cfg is not None

    # 0. Pre-retirement salary gap reminder (C1)
    start_year = cfg.simulation_assumptions.start_year
    pre_ret_members = [m for m in cfg.household.members if m.retirement_date.year > start_year]
    if pre_ret_members:
        latest_ret = max(m.retirement_date.year for m in pre_ret_members)
        alerts.append(
            DashboardAlert(
                severity="info",
                title="Pre-Retirement Years Modeled Without Salary",
                detail=(
                    f"Start Year ({start_year}) precedes retirement ({latest_ret}). "
                    "Centsibility models retirement withdrawals only (no W-2 salary); "
                    "set Start Year to retirement or set employer ACA coverage until then."
                ),
                href="/setup/profile#assumptions",
                link_label="Review Start Year",
            )
        )

    # 1. Harvestable tax losses across taxable lots
    loss_lots = [lot for lot in lots if lot.cost_basis_usd > lot.current_value_usd]
    total_harvestable_loss = quantize_cents(
        sum((lot.cost_basis_usd - lot.current_value_usd for lot in loss_lots), ZERO)
    )
    if total_harvestable_loss >= HARVEST_LOSS_ALERT_MIN_USD:
        lot_noun = "lot holds" if len(loss_lots) == 1 else "lots hold"
        alerts.append(
            DashboardAlert(
                severity="info",
                title="Tax-Loss Harvest Opportunity",
                detail=(
                    f"{len(loss_lots)} taxable {lot_noun} ${total_harvestable_loss:,.2f} in "
                    "unrealized losses to offset gains or ordinary income."
                ),
                href="/withdrawals?strategy=tax_loss_then_high_basis",
                link_label="Review Lots",
            )
        )

    # 2. Short-term lots approaching Long-Term status within 45 days
    near_lt_lots: list[tuple[str, int]] = []
    for lot in lots:
        if lot.current_value_usd <= ZERO or lot.quantity <= ZERO:
            continue
        if term_for(lot.acquired_date, as_of) == "short":
            lt_date = one_year_after(lot.acquired_date)
            days_left = max(0, (lt_date - as_of).days + 1)
            if days_left <= NEAR_LONG_TERM_DAYS:
                near_lt_lots.append((lot.symbol.upper(), days_left))
    if near_lt_lots:
        near_lt_lots.sort(key=lambda item: item[1])
        first_sym, min_days = near_lt_lots[0]
        st_noun = "lot turns" if len(near_lt_lots) == 1 else "lots turn"
        alerts.append(
            DashboardAlert(
                severity="warn",
                title="Lots Turning Long-Term Soon",
                detail=(
                    f"{len(near_lt_lots)} short-term {st_noun} Long-Term within "
                    f"{NEAR_LONG_TERM_DAYS} days (soonest: {first_sym} in {min_days}d)."
                ),
                href="/setup/lots",
                link_label="Inspect Lots",
            )
        )

    # 3. Single-stock concentration watch (excluding broad index / cash ETFs)
    if investable_total > ZERO:
        symbol_totals: dict[str, Decimal] = {}
        for lot in lots:
            sym = lot.symbol.strip().upper()
            symbol_totals[sym] = quantize_cents(
                symbol_totals.get(sym, ZERO) + lot.current_value_usd
            )
        for pos in positions:
            sym = pos.symbol.strip().upper()
            symbol_totals[sym] = quantize_cents(
                symbol_totals.get(sym, ZERO) + pos.current_value_usd
            )
        concentrated = [
            (sym, val, val / investable_total)
            for sym, val in symbol_totals.items()
            if sym not in _DIVERSIFIED_INDEX_SYMBOLS
            and " " not in sym
            and (val / investable_total) >= CONCENTRATION_ALERT_THRESHOLD
        ]
        concentrated.sort(key=lambda item: item[1], reverse=True)
        if concentrated:
            top_sym, top_val, top_pct = concentrated[0]
            alerts.append(
                DashboardAlert(
                    severity="warn",
                    title=f"Concentrated Position: {top_sym}",
                    detail=(
                        f"{top_sym} is {quantize_cents(top_pct * HUNDRED)}% of your investable "
                        f"portfolio (${top_val:,.2f})."
                    ),
                    href=f"/withdrawals?strategy=concentrated_derisk&priority_symbol={top_sym}",
                    link_label="De-risk in Planner",
                )
            )

    # 4. Upcoming ARM reset within 36 months
    home = cfg.primary_residence_ca
    if (
        home is not None
        and home.enabled
        and home.mortgage.is_arm
        and home.mortgage.arm_reset_date is not None
    ):
        days_to_reset = (home.mortgage.arm_reset_date - as_of).days
        if 0 <= days_to_reset <= 1095:
            cur_rate = quantize_cents(home.mortgage.interest_rate_annual * HUNDRED)
            post_rate = (
                quantize_cents(home.mortgage.arm_post_reset_rate_annual * HUNDRED)
                if home.mortgage.arm_post_reset_rate_annual is not None
                else cur_rate
            )
            alerts.append(
                DashboardAlert(
                    severity="warn",
                    title=f"ARM Rate Reset: {home.mortgage.arm_reset_date.isoformat()}",
                    detail=(
                        f"Primary mortgage resets from {cur_rate}% to modeled {post_rate}% — "
                        "evaluate keep vs. early payoff."
                    ),
                    href="/mortgage",
                    link_label="Compare Payoff",
                )
            )

    # 5. Early mortgage payoff advantage
    if bundle.mortgage_comparison is not None:
        best_early = max(
            bundle.mortgage_comparison.early_payoff_scenarios,
            key=lambda s: s.net_worth_delta_vs_keep_usd,
            default=None,
        )
        if (
            best_early is not None
            and best_early.net_worth_delta_vs_keep_usd >= MORTGAGE_PAYOFF_ADVANTAGE_MIN_USD
        ):
            alerts.append(
                DashboardAlert(
                    severity="ok",
                    title=f"Early Payoff Beats Keeping ({best_early.payoff_year})",
                    detail=(
                        f"{best_early.label} improves projected ending net worth by "
                        f"+${best_early.net_worth_delta_vs_keep_usd:,.2f}."
                    ),
                    href="/mortgage",
                    link_label="View Mortgage",
                )
            )

    return tuple(alerts[:5])


def _collect_milestones(
    *,
    bundle: PlanBundle,
    spending_dated: tuple[tuple[str, Decimal, date], ...],
) -> tuple[MilestoneItem, ...]:
    cfg = bundle.config
    assert cfg is not None
    start_year = cfg.simulation_assumptions.start_year

    raw_items: list[MilestoneItem] = []

    def _add(yr: int, category: str, title: str, detail: str) -> None:
        if yr < start_year:
            return
        raw_items.append(
            MilestoneItem(
                year=yr,
                years_away=yr - start_year,
                category=category,
                title=title,
                detail=detail,
            )
        )

    # Household member milestones: retirement, age 59.5/60, Medicare 65, SS claiming, RMD
    for m in cfg.household.members:
        who = m.id.replace("_", " ").title()
        _add(
            m.retirement_date.year,
            "Retirement",
            f"{who} retires",
            m.retirement_date.isoformat(),
        )
        age60_yr = m.birth_date.year + 60
        _add(age60_yr, "Liquidity", f"{who} reaches 59.5+", "Penalty-free IRA/401(k) access")
        medicare_yr = m.birth_date.year + 65
        aca_label = "Covered CA" if cfg.household.state == "CA" else "ACA Marketplace"
        _add(medicare_yr, "Healthcare", f"{who} enters Medicare", f"Age 65 · leaves {aca_label}")
        if m.social_security.eligible and m.social_security.pia_monthly_usd > ZERO:
            ss_yr = m.birth_date.year + m.social_security.claiming_age
            _add(
                ss_yr,
                "Income",
                f"{who} claims Social Security",
                f"Age {m.social_security.claiming_age}",
            )
        rmd_age = rmd_start_age(m.birth_date.year)
        _add(
            m.birth_date.year + rmd_age,
            "Tax",
            f"{who} RMDs begin",
            f"Age {rmd_age} (SECURE 2.0)",
        )

    # Dated temporary expenses ending
    for name, annual_amt, end_dt in spending_dated:
        if annual_amt > ZERO:
            _add(
                end_dt.year,
                "Spending",
                f"{name} ends",
                f"Frees ${annual_amt:,.0f}/yr ({end_dt.isoformat()})",
            )

    # Primary home ARM reset, mortgage payoff, HELOC dates
    home = cfg.primary_residence_ca
    if home is not None and home.enabled:
        if home.mortgage.is_arm and home.mortgage.arm_reset_date is not None:
            _add(
                home.mortgage.arm_reset_date.year,
                "Mortgage",
                "Primary ARM rate reset",
                home.mortgage.arm_reset_date.isoformat(),
            )
        if home.mortgage.current_balance_usd > ZERO:
            _add(
                home.mortgage.payoff_date.year,
                "Mortgage",
                "Primary mortgage paid off",
                home.mortgage.payoff_date.isoformat(),
            )
        if home.heloc is not None and home.heloc.enabled and home.heloc.current_balance_usd > ZERO:
            if home.heloc.interest_only_until_date is not None:
                _add(
                    home.heloc.interest_only_until_date.year,
                    "Debt",
                    "HELOC draw period ends",
                    home.heloc.interest_only_until_date.isoformat(),
                )
            if home.heloc.payoff_date is not None:
                _add(
                    home.heloc.payoff_date.year,
                    "Debt",
                    "HELOC payoff date",
                    home.heloc.payoff_date.isoformat(),
                )

    # Existing Roth conversion cohort 5-year ladder unlocks
    cohort_unlocks: dict[int, Decimal] = {}
    for acct in cfg.accounts:
        for c in acct.conversion_cohorts:
            unlock_yr = c.tax_year + 5
            amt = quantize_cents(c.taxable_converted_usd + c.nontaxable_converted_usd)
            if unlock_yr >= start_year and amt > ZERO:
                cohort_unlocks[unlock_yr] = quantize_cents(
                    cohort_unlocks.get(unlock_yr, ZERO) + amt
                )
    for unlock_yr, amt in sorted(cohort_unlocks.items()):
        _add(
            unlock_yr,
            "Roth Ladder",
            "Roth tranche unlocks",
            f"${amt:,.0f} penalty-free (5-yr rule)",
        )

    # Sort chronologically and take the next 6 distinct milestones
    raw_items.sort(key=lambda item: (item.year, item.category, item.title))
    seen: set[tuple[int, str]] = set()
    unique: list[MilestoneItem] = []
    for item in raw_items:
        key = (item.year, item.title)
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
        if len(unique) >= 6:
            break
    return tuple(unique)


@dataclass(frozen=True)
class _BalanceSheetSnapshot:
    total_net_worth_usd: Decimal
    total_assets_usd: Decimal
    total_liabilities_usd: Decimal
    investable_portfolio_usd: Decimal
    liquid_portfolio_usd: Decimal
    retirement_portfolio_usd: Decimal
    primary_home_value_usd: Decimal
    primary_mortgage_balance_usd: Decimal
    primary_heloc_balance_usd: Decimal
    primary_home_equity_usd: Decimal
    foreign_rental_value_usd: Decimal
    foreign_rental_debt_usd: Decimal
    foreign_rental_equity_usd: Decimal
    net_worth_buckets: tuple[BucketSlice, ...]
    allocation_slices: tuple[BucketSlice, ...]


def _compute_balance_sheet(
    cfg: CentsibilityConfig,
    effective_accounts: list[UiAccount],
    lots: list[UiTaxLot],
) -> _BalanceSheetSnapshot:
    """Aggregate investable buckets, real-estate equity, net worth, and allocation slices."""
    cash_total = ZERO
    taxable_total = ZERO
    trad_total = ZERO
    roth_total = ZERO
    hsa_total = ZERO
    alloc_totals: dict[str, Decimal] = {}

    for acct in effective_accounts:
        bal = acct.balance_usd
        if acct.tax_bucket is TaxBucket.CASH_TREASURY:
            cash_total = quantize_cents(cash_total + bal)
        elif acct.tax_bucket is TaxBucket.TAXABLE_BROKERAGE:
            taxable_total = quantize_cents(taxable_total + bal)
        elif acct.tax_bucket in (
            TaxBucket.TRADITIONAL_401K,
            TaxBucket.TRADITIONAL_403B,
            TaxBucket.TRADITIONAL_IRA,
        ):
            trad_total = quantize_cents(trad_total + bal)
        elif acct.tax_bucket in (TaxBucket.ROTH_IRA, TaxBucket.ROTH_401K):
            roth_total = quantize_cents(roth_total + bal)
        elif acct.tax_bucket is TaxBucket.HSA:
            hsa_total = quantize_cents(hsa_total + bal)

        for asset_key, weight in acct.asset_class_weights.items():
            alloc_totals[asset_key] = quantize_cents(
                alloc_totals.get(asset_key, ZERO) + (bal * weight)
            )

    investable_total = quantize_cents(
        cash_total + taxable_total + trad_total + roth_total + hsa_total
    )
    liquid_total = quantize_cents(cash_total + taxable_total)
    retirement_total = quantize_cents(trad_total + roth_total + hsa_total)

    # Primary CA residence equity
    primary_val = ZERO
    primary_mort = ZERO
    primary_heloc = ZERO
    if cfg.primary_residence_ca is not None and cfg.primary_residence_ca.enabled:
        primary_val = quantize_cents(cfg.primary_residence_ca.current_market_value_usd)
        primary_mort = quantize_cents(cfg.primary_residence_ca.mortgage.current_balance_usd)
        if (
            cfg.primary_residence_ca.heloc is not None
            and cfg.primary_residence_ca.heloc.enabled
        ):
            primary_heloc = quantize_cents(cfg.primary_residence_ca.heloc.current_balance_usd)
    primary_equity = quantize_cents(max(ZERO, primary_val - primary_mort - primary_heloc))

    # Foreign rental estimated equity (purchase price * spot FX minus mortgage balance * spot FX)
    foreign_val = ZERO
    foreign_debt = ZERO
    foreign_equity = ZERO
    for rental in cfg.foreign_rental_properties:
        spot = rental.fx_assumptions.spot_usd_per_native
        val_usd = quantize_cents(rental.purchase_price_native * spot)
        debt_usd = quantize_cents(rental.mortgage.current_balance_native * spot)
        eq_usd = quantize_cents(max(ZERO, val_usd - debt_usd))
        foreign_val = quantize_cents(foreign_val + val_usd)
        foreign_debt = quantize_cents(foreign_debt + debt_usd)
        foreign_equity = quantize_cents(foreign_equity + eq_usd)

    total_assets = quantize_cents(investable_total + primary_val + foreign_val)
    total_liabilities = quantize_cents(primary_mort + primary_heloc + foreign_debt)
    total_net_worth = quantize_cents(investable_total + primary_equity + foreign_equity)

    # Net worth by bucket slices
    taxable_basis = quantize_cents(sum((lot.cost_basis_usd for lot in lots), ZERO))
    taxable_mkt = quantize_cents(sum((lot.current_value_usd for lot in lots), ZERO))
    taxable_note = ""
    if lots:
        unrealized = quantize_cents(taxable_mkt - taxable_basis)
        sign = "+" if unrealized >= ZERO else "-"
        lot_lbl = "lot" if len(lots) == 1 else "lots"
        taxable_note = f"{len(lots)} {lot_lbl} · {sign}${abs(unrealized):,.0f} unrealized"

    tax_free_total = quantize_cents(roth_total + hsa_total)
    tax_free_note = (
        f"Roth ${roth_total:,.0f} + HSA ${hsa_total:,.0f}"
        if hsa_total > ZERO
        else "Roth IRA / 401(k)"
    )

    nw_slices: list[BucketSlice] = []
    bucket_defs = [
        ("cash", "Cash / Treasury", cash_total, "seg-cash", "Immediate spending buffer"),
        ("taxable", "Taxable Brokerage", taxable_total, "seg-taxable", taxable_note),
        ("traditional", "Tax-Deferred (401k / IRA)", trad_total, "seg-trad", "Pre-tax retirement"),
        ("tax_free", "Tax-Free (Roth + HSA)", tax_free_total, "seg-roth", tax_free_note),
    ]
    for key, label, amt, css, note in bucket_defs:
        if amt > ZERO:
            nw_slices.append(
                BucketSlice(
                    key=key,
                    label=label,
                    amount_usd=amt,
                    pct_of_total=_pct_share(amt, total_net_worth),
                    color_class=css,
                    note=note,
                )
            )
    if primary_val > ZERO:
        debt_parts = primary_mort + primary_heloc
        home_note = (
            f"Value ${primary_val:,.0f} − Debt ${debt_parts:,.0f}"
            if debt_parts > ZERO
            else "Owned free & clear"
        )
        nw_slices.append(
            BucketSlice(
                key="primary_home",
                label="CA Primary Home Equity",
                amount_usd=primary_equity,
                pct_of_total=_pct_share(primary_equity, total_net_worth),
                color_class="seg-home",
                note=home_note,
            )
        )
    if cfg.foreign_rental_properties:
        n_rentals = len(cfg.foreign_rental_properties)
        rental_note = (
            f"Est. at purchase × spot FX ({n_rentals} prop · Debt ${foreign_debt:,.0f})"
            if foreign_debt > ZERO
            else f"Est. at purchase × spot FX ({n_rentals} prop)"
        )
        nw_slices.append(
            BucketSlice(
                key="foreign_rental",
                label="Foreign Rental Equity (Est.)",
                amount_usd=foreign_equity,
                pct_of_total=_pct_share(foreign_equity, total_net_worth),
                color_class="seg-rental",
                note=rental_note,
            )
        )

    # Portfolio asset allocation slices
    alloc_slices: list[BucketSlice] = []
    ordered_keys = ["us_equity", "intl_equity", "bonds", "cash_treasury"]
    extra_keys = sorted(k for k in alloc_totals if k not in ordered_keys)
    for key in [*ordered_keys, *extra_keys]:
        amt = alloc_totals.get(key, ZERO)
        if amt <= ZERO:
            continue
        label, css = _ASSET_CLASS_META.get(key, (key.replace("_", " ").title(), "seg-other"))
        alloc_slices.append(
            BucketSlice(
                key=key,
                label=label,
                amount_usd=amt,
                pct_of_total=_pct_share(amt, investable_total),
                color_class=css,
            )
        )

    return _BalanceSheetSnapshot(
        total_net_worth_usd=total_net_worth,
        total_assets_usd=total_assets,
        total_liabilities_usd=total_liabilities,
        investable_portfolio_usd=investable_total,
        liquid_portfolio_usd=liquid_total,
        retirement_portfolio_usd=retirement_total,
        primary_home_value_usd=primary_val,
        primary_mortgage_balance_usd=primary_mort,
        primary_heloc_balance_usd=primary_heloc,
        primary_home_equity_usd=primary_equity,
        foreign_rental_value_usd=foreign_val,
        foreign_rental_debt_usd=foreign_debt,
        foreign_rental_equity_usd=foreign_equity,
        net_worth_buckets=_assign_bar_segments(nw_slices),
        allocation_slices=_assign_bar_segments(alloc_slices),
    )


def _compute_plan_verdict(bundle: PlanBundle) -> tuple[str, str]:
    assert bundle.deterministic is not None
    mc_succ = bundle.monte_carlo.success_rate if bundle.monte_carlo is not None else Decimal("1")
    det_shortfall = bundle.deterministic.total_shortfall_usd
    if mc_succ >= Decimal("0.90") and det_shortfall <= Decimal("1.00"):
        return "On Track", "ok"
    if mc_succ >= Decimal("0.75") and det_shortfall <= Decimal("1.00"):
        return "Watch", "warn"
    return "At Risk", "err"


def _compute_aca_gauge(
    cfg: CentsibilityConfig, row0: LedgerYearRow
) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal]:
    aca_tables = load_aca_tables()
    fpl_y1 = compute_fpl_usd(
        cfg.household.household_size,
        inflation_factor=row0.inflation_factor,
        tables=aca_tables,
    )
    aca_cliff_400 = quantize_cents(fpl_y1 * aca_tables.subsidy_cliff_fpl)
    aca_target_ceil = quantize_cents(fpl_y1 * cfg.aca_covered_ca.target_fpl_ceiling_pct)
    aca_magi = row0.solve_result.tax_result.aca_magi
    aca_bar_pct = _format_pct_bar(aca_magi / aca_cliff_400) if aca_cliff_400 > ZERO else ZERO
    aca_target_marker_pct = (
        _format_pct_bar(aca_target_ceil / aca_cliff_400)
        if aca_cliff_400 > ZERO
        else Decimal("97.5")
    )
    return aca_cliff_400, aca_target_ceil, aca_magi, aca_bar_pct, aca_target_marker_pct


def _compute_data_freshness(
    latest_ts: str | None, today: date
) -> tuple[str | None, int | None, bool]:
    if not latest_ts:
        return None, None, False
    try:
        dt = datetime.fromisoformat(latest_ts)
        last_updated = dt.date().isoformat()
        days_since = max(0, (today - dt.date()).days)
        return last_updated, days_since, days_since > STALE_DATA_DAYS
    except ValueError:
        return latest_ts[:10], None, False


def build_dashboard_summary(
    bundle: PlanBundle,
    *,
    store: CentsibilityStore,
    scenario: ScenarioOverrides,
    target_buffer_months: int = DEFAULT_TARGET_BUFFER_MONTHS,
    as_of: date | None = None,
) -> DashboardSummary | None:
    """Assemble the complete Dashboard view-model from the active `PlanBundle` and SQLite store."""
    if bundle.deterministic is None or bundle.config is None:
        return None

    today = as_of or date.today()
    cfg = bundle.config
    row0 = bundle.deterministic.rows[0]
    s0 = row0.solve_result
    a0 = s0.aca_result

    profile = store.get_profile()
    raw_accounts = store.list_accounts()
    lots = store.list_lots()
    positions = store.list_positions()
    spending = store.get_spending()

    lots_val_by_acct: dict[str, Decimal] = {}
    for lot in lots:
        lots_val_by_acct[lot.account_id] = quantize_cents(
            lots_val_by_acct.get(lot.account_id, ZERO) + lot.current_value_usd
        )
    positions_val_by_acct: dict[str, Decimal] = {}
    for pos in positions:
        positions_val_by_acct[pos.account_id] = quantize_cents(
            positions_val_by_acct.get(pos.account_id, ZERO) + pos.current_value_usd
        )
    eff_bal_map = effective_account_balances(
        raw_accounts, lots_val_by_acct, positions_val_by_acct
    )
    effective_accounts = [
        acct.model_copy(update={"balance_usd": eff_bal_map[acct.id]}) for acct in raw_accounts
    ]

    bs = _compute_balance_sheet(cfg, effective_accounts, lots)

    # Cash-buffer withdrawal plan (18-month default)
    withdrawal_plan = plan_cash_buffer_withdrawal(
        profile=profile,
        accounts=effective_accounts,
        lots=lots,
        spending=spending,
        target_buffer_months=target_buffer_months,
        sale_date=today,
    )
    runway = withdrawal_plan.current_runway_months
    if runway >= Decimal(target_buffer_months):
        cash_status = "ok"
    elif runway >= Decimal(max(6, target_buffer_months // 2)):
        cash_status = "warn"
    else:
        cash_status = "err"

    # Year 1 cash flow snapshot
    neg_rental_cf = quantize_cents(max(ZERO, -row0.foreign_rental_net_cf_usd))
    y1_taxes = quantize_cents(s0.tax_result.federal_total_tax + s0.tax_result.ca_total_tax)
    y1_aca_irmaa = quantize_cents(
        a0.net_premium_annual_usd + s0.tax_result.irmaa.total_medicare_part_b_and_irmaa_annual_usd
    )
    y1_outflows = quantize_cents(
        row0.total_spending_usd + neg_rental_cf + y1_taxes + y1_aca_irmaa
    )
    # Discretionary Traditional draws only (mandatory RMD/SEPP is already in Fixed Inflows)
    y1_trad_draw = quantize_cents(
        s0.withdrawal_traditional_penalty_free_usd + s0.withdrawal_traditional_penalized_usd
    )
    # Roth withdrawal_roth_usd already includes any penalized portion; do not double-count
    y1_roth_hsa_draw = quantize_cents(s0.withdrawal_roth_usd + s0.withdrawal_hsa_usd)
    y1_implied_wr = (
        s0.total_withdrawals_usd / bs.investable_portfolio_usd
        if bs.investable_portfolio_usd > ZERO
        else ZERO
    )

    verdict_label, verdict_tone = _compute_plan_verdict(bundle)
    aca_cliff_400, aca_target_ceil, aca_magi, aca_bar_pct, aca_target_marker_pct = (
        _compute_aca_gauge(cfg, row0)
    )
    alerts = _collect_alerts(
        bundle=bundle,
        lots=lots,
        positions=positions,
        investable_total=bs.investable_portfolio_usd,
        as_of=today,
    )
    spending_profile = spending.to_spending_profile() if spending is not None else None
    milestones = _collect_milestones(
        bundle=bundle,
        spending_dated=spending_profile.dated_expenses if spending_profile else (),
    )
    last_updated_date, days_since_update, is_stale = _compute_data_freshness(
        store.latest_updated_at(), today
    )
    scenario_labels = _scenario_labels(scenario)

    return DashboardSummary(
        has_active_scenario=bool(scenario_labels),
        active_scenario_labels=scenario_labels,
        total_net_worth_usd=bs.total_net_worth_usd,
        total_assets_usd=bs.total_assets_usd,
        total_liabilities_usd=bs.total_liabilities_usd,
        investable_portfolio_usd=bs.investable_portfolio_usd,
        liquid_portfolio_usd=bs.liquid_portfolio_usd,
        retirement_portfolio_usd=bs.retirement_portfolio_usd,
        primary_home_value_usd=bs.primary_home_value_usd,
        primary_mortgage_balance_usd=bs.primary_mortgage_balance_usd,
        primary_heloc_balance_usd=bs.primary_heloc_balance_usd,
        primary_home_equity_usd=bs.primary_home_equity_usd,
        foreign_rental_value_usd=bs.foreign_rental_value_usd,
        foreign_rental_debt_usd=bs.foreign_rental_debt_usd,
        foreign_rental_equity_usd=bs.foreign_rental_equity_usd,
        foreign_rental_count=len(cfg.foreign_rental_properties),
        cash_buffer_usd=withdrawal_plan.current_cash_usd,
        monthly_spending_usd=withdrawal_plan.monthly_spending_usd,
        cash_runway_months=runway,
        target_buffer_months=target_buffer_months,
        cash_status=cash_status,
        year1_year=row0.year,
        year1_essential_living_usd=row0.essential_non_housing_usd,
        year1_discretionary_living_usd=row0.discretionary_non_housing_usd,
        year1_work_expenses_usd=row0.work_expenses_usd,
        year1_dated_expenses_usd=row0.dated_expenses_usd,
        year1_primary_housing_usd=row0.primary_housing_outflow_usd,
        year1_neg_rental_cf_usd=neg_rental_cf,
        year1_total_spending_usd=row0.total_spending_usd,
        year1_taxes_usd=y1_taxes,
        year1_aca_irmaa_usd=y1_aca_irmaa,
        year1_total_outflows_usd=y1_outflows,
        year1_monthly_spending_usd=quantize_cents(row0.total_spending_usd / TWELVE),
        year1_monthly_outflows_usd=quantize_cents(y1_outflows / TWELVE),
        year1_fixed_inflows_usd=s0.fixed_cash_inflows_usd,
        year1_draw_cash_usd=s0.withdrawal_cash_treasury_usd,
        year1_draw_taxable_usd=s0.withdrawal_taxable_gross_usd,
        year1_draw_traditional_usd=y1_trad_draw,
        year1_draw_roth_hsa_usd=y1_roth_hsa_draw,
        year1_discretionary_withdrawals_usd=s0.discretionary_withdrawals_usd,
        year1_total_withdrawals_usd=s0.total_withdrawals_usd,
        year1_shortfall_usd=s0.shortfall_usd,
        year1_implied_wr_pct=y1_implied_wr,
        plan_verdict_label=verdict_label,
        plan_verdict_tone=verdict_tone,
        net_worth_buckets=bs.net_worth_buckets,
        allocation_slices=bs.allocation_slices,
        withdrawal_plan=withdrawal_plan,
        withdrawal_needed=withdrawal_plan.target_net_cash_to_raise_usd > ZERO,
        withdrawal_lot_count=len(withdrawal_plan.trades),
        roth_ladder_enabled=cfg.retirement_strategy.enable_roth_conversion_ladder,
        roth_conversion_usd=s0.roth_conversion_usd,
        roth_conversion_limiter=s0.roth_conversion_limiter or "",
        aca_pre65_active=a0.pre_65_covered_count > 0,
        aca_magi_usd=aca_magi,
        aca_fpl_ratio=a0.fpl_ratio,
        aca_target_ceiling_usd=aca_target_ceil,
        aca_cliff_400_usd=aca_cliff_400,
        aca_headroom_to_target_usd=a0.magi_headroom_to_target_usd,
        aca_headroom_to_cliff_usd=a0.magi_headroom_to_400_cliff_usd,
        aca_hit_cliff=a0.hit_400_fpl_cliff,
        aca_bar_pct=aca_bar_pct,
        aca_target_marker_pct=aca_target_marker_pct,
        aca_net_premium_usd=a0.net_premium_annual_usd,
        aca_ptc_subsidy_usd=a0.premium_tax_credit_annual_usd,
        alerts=alerts,
        milestones=milestones,
        last_updated_date=last_updated_date,
        days_since_update=days_since_update,
        is_stale=is_stale,
    )
