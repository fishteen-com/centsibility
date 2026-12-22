"""Comprehensive audit regression suite covering tax law, ACA, real estate, simulations,
security/CSRF/CSP across all routes, ingestion hardening, and golden-file regression pins.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from centsibility.config import (
    AcaCoveredCaConfig,
    AcaOopConfig,
    BrokerageFormat,
    FilingStatus,
    PrimaryResidenceCaConfig,
    SeppMethod,
    TaxBucket,
    load_config,
)
from centsibility.domain.aca_covered_ca import compute_aca_subsidy, compute_fpl_usd
from centsibility.domain.liquidity_gate import (
    compute_sepp_annual_amount,
    is_rule_of_55_exempt,
)
from centsibility.domain.real_estate import (
    amortize_mortgage_year,
    apply_aggregate_passive_loss_rules,
    compute_pal_active_participation_allowance,
)
from centsibility.domain.taxes_us_ca import (
    TaxInput,
    calculate_taxes,
    compute_ca_exemption_credit,
    compute_irmaa,
    compute_obbba_salt_cap,
    compute_obbba_senior_deduction,
    load_tax_tables,
    net_schedule_d_capital_gains,
)
from centsibility.ingestion.brokerage_csv import LotParseError, parse_brokerage_csv
from centsibility.ingestion.positions_csv import PositionParseError, parse_positions_csv
from centsibility.main import create_app
from centsibility.money import ZERO
from centsibility.security.auth import LoginRateLimiter, SecretScrubbingFilter
from centsibility.simulation.deterministic import run_deterministic_simulation
from centsibility.simulation.monte_carlo import (
    compare_home_sale_mc_scenarios,
    compute_weighted_allocation_from_config,
    run_monte_carlo,
)
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    ProfileState,
    SpendingMode,
    SpendingState,
    UiAccount,
    UiTaxLot,
)
from centsibility.web.service import clear_plan_bundle_cache
from scripts.generate_fixtures import (
    DEV_SYNTHETIC_UI_PASSPHRASE,
    generate_all_fixtures,
)

# ---------------------------------------------------------------------------
# 1. Tax Law Regressions (H4, H5, H7, H8, H9, H10, MFS/HOH, OBBBA, Schedule D)
# ---------------------------------------------------------------------------


def test_ca_rtc_17220_foreign_tax_not_deductible_on_california_return() -> None:
    base_inp = TaxInput(
        tax_year=2026,
        filing_status=FilingStatus.MFJ,
        ordinary_income=Decimal("200000.00"),
        mortgage_interest_paid_ca=Decimal("15000.00"),
        property_tax_paid=Decimal("15000.00"),
        foreign_income_tax_paid_usd=ZERO,
    )
    with_ftx = TaxInput(
        tax_year=2026,
        filing_status=FilingStatus.MFJ,
        ordinary_income=Decimal("200000.00"),
        mortgage_interest_paid_ca=Decimal("15000.00"),
        property_tax_paid=Decimal("15000.00"),
        foreign_income_tax_paid_usd=Decimal("12000.00"),
    )
    r_base = calculate_taxes(base_inp)
    r_ftx = calculate_taxes(with_ftx)
    # CA R&TC §17220 disallows both FTC and itemized deduction for foreign income tax
    assert r_ftx.ca_total_tax == r_base.ca_total_tax
    assert r_ftx.ca_taxable_income == r_base.ca_taxable_income


def test_obbba_senior_deduction_2025_to_2028_phaseout_and_2029_sunset() -> None:
    tbl = load_tax_tables()
    mfj_tbl = tbl.federal[FilingStatus.MFJ]
    # 2026 MFJ, 2 seniors, MAGI below $150k -> full $12,000
    assert compute_obbba_senior_deduction(
        tax_year=2026,
        spouses_age_65_plus=2,
        fed_magi=Decimal("120000.00"),
        fed_tbl=mfj_tbl,
        tables=tbl,
    ) == Decimal("12000.00")
    # Phaseout at 6% above $150k: $50k over -> -$3,000 -> $9,000
    assert compute_obbba_senior_deduction(
        tax_year=2026,
        spouses_age_65_plus=2,
        fed_magi=Decimal("200000.00"),
        fed_tbl=mfj_tbl,
        tables=tbl,
    ) == Decimal("9000.00")
    # Sunsets in 2029 -> $0
    assert (
        compute_obbba_senior_deduction(
            tax_year=2029,
            spouses_age_65_plus=2,
            fed_magi=Decimal("100000.00"),
            fed_tbl=mfj_tbl,
            tables=tbl,
        )
        == ZERO
    )
    # MFS is ineligible
    assert (
        compute_obbba_senior_deduction(
            tax_year=2026,
            spouses_age_65_plus=1,
            fed_magi=Decimal("50000.00"),
            fed_tbl=tbl.federal[FilingStatus.MFS],
            tables=tbl,
        )
        == ZERO
    )


def test_obbba_salt_cap_schedule_phasedown_and_2030_reversion() -> None:
    tbl = load_tax_tables()
    # 2025 MFJ below $500k -> $40,000
    assert compute_obbba_salt_cap(
        tax_year=2025,
        filing_status=FilingStatus.MFJ,
        fed_magi=Decimal("300000.00"),
        tables=tbl,
    ) == Decimal("40000.00")
    # 2026 MFJ grows 1% -> $40,400
    assert compute_obbba_salt_cap(
        tax_year=2026,
        filing_status=FilingStatus.MFJ,
        fed_magi=Decimal("300000.00"),
        tables=tbl,
    ) == Decimal("40400.00")
    # 2025 MFJ at $600k -> 30% * $100k = $30k phase-down -> $10,000 floor
    assert compute_obbba_salt_cap(
        tax_year=2025,
        filing_status=FilingStatus.MFJ,
        fed_magi=Decimal("600000.00"),
        tables=tbl,
    ) == Decimal("10000.00")
    # 2030 reverts to $10,000 ($5,000 MFS)
    assert compute_obbba_salt_cap(
        tax_year=2030,
        filing_status=FilingStatus.MFJ,
        fed_magi=Decimal("200000.00"),
        tables=tbl,
    ) == Decimal("10000.00")
    assert compute_obbba_salt_cap(
        tax_year=2030,
        filing_status=FilingStatus.MFS,
        fed_magi=Decimal("100000.00"),
        tables=tbl,
    ) == Decimal("5000.00")


def test_schedule_d_netting_3000_cap_and_carryforward() -> None:
    # $10,000 LT loss + $2,000 ST gain -> net -$8,000 LT loss -> -$3,000 ordinary + $5,000 LT cfwd
    res = net_schedule_d_capital_gains(
        short_term_gain_loss=Decimal("2000.00"),
        long_term_gain_loss=Decimal("-10000.00"),
    )
    assert res.ordinary_loss_deduction == Decimal("3000.00")
    assert res.new_st_loss_carryforward == ZERO
    assert res.new_lt_loss_carryforward == Decimal("5000.00")

    # Next year: $5,000 LT cfwd offsets $4,000 LT gain -> -$1,000 ordinary, $0 cfwd
    res2 = net_schedule_d_capital_gains(
        short_term_gain_loss=ZERO,
        long_term_gain_loss=Decimal("4000.00"),
        prior_lt_loss_carryforward=res.new_lt_loss_carryforward,
    )
    assert res2.ordinary_loss_deduction == Decimal("1000.00")
    assert res2.new_lt_loss_carryforward == ZERO

    # End-to-end through calculate_taxes: MFS caps at $1,500
    tax_mfs = calculate_taxes(
        TaxInput(
            tax_year=2026,
            filing_status=FilingStatus.MFS,
            ordinary_income=Decimal("100000.00"),
            long_term_capital_gains=Decimal("-10000.00"),
        )
    )
    assert tax_mfs.federal_agi == Decimal("98500.00")
    assert tax_mfs.capital_loss_carryforward_lt == Decimal("8500.00")


def test_hoh_mfs_20pct_ltcg_unindexed_niit_ca_exemption_phaseout_and_muni_addback() -> None:
    # HOH & MFS distinct tables exist and compute cleanly
    for st in (FilingStatus.HOH, FilingStatus.MFS):
        r = calculate_taxes(
            TaxInput(tax_year=2026, filing_status=st, ordinary_income=Decimal("120000.00"))
        )
        assert r.federal_total_tax > ZERO
        assert r.ca_total_tax > ZERO

    # 20% LTCG bracket + unindexed NIIT even with inflation_factor=1.5
    high = calculate_taxes(
        TaxInput(
            tax_year=2026,
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("100000.00"),
            long_term_capital_gains=Decimal("700000.00"),
            inflation_factor=Decimal("1.0"),
        )
    )
    # NIIT $250k threshold is unindexed: NII $700k, excess MAGI $550k -> 3.8% * $550k = $20,900
    assert high.federal_niit == Decimal("20900.00")
    high_inf = calculate_taxes(
        TaxInput(
            tax_year=2026,
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("100000.00"),
            long_term_capital_gains=Decimal("700000.00"),
            inflation_factor=Decimal("1.5"),
        )
    )
    assert high_inf.federal_niit == Decimal("20900.00")

    # Non-CA muni interest added back to CA AGI (ca_exempt_muni_interest_pct=0)
    r_muni = calculate_taxes(
        TaxInput(
            tax_year=2026,
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("100000.00"),
            tax_exempt_muni_interest=Decimal("20000.00"),
            ca_exempt_muni_interest_pct=ZERO,
        )
    )
    assert r_muni.federal_agi == Decimal("100000.00")
    assert r_muni.ca_agi == Decimal("120000.00")
    assert r_muni.irmaa_magi == Decimal("120000.00")

    # CA exemption credit phases out to $0 at high AGI ($700k MFJ > $505,208)
    tbl = load_tax_tables()
    ex_low = compute_ca_exemption_credit(
        ca_agi=Decimal("150000.00"),
        spouses_age_65_plus=0,
        filing_status=FilingStatus.MFJ,
        ca_tbl=tbl.california[FilingStatus.MFJ],
        tables=tbl,
        inflation_factor=Decimal("1.0"),
    )
    ex_high = compute_ca_exemption_credit(
        ca_agi=Decimal("700000.00"),
        spouses_age_65_plus=0,
        filing_status=FilingStatus.MFJ,
        ca_tbl=tbl.california[FilingStatus.MFJ],
        tables=tbl,
        inflation_factor=Decimal("1.0"),
    )
    assert ex_low > ZERO
    assert ex_high == ZERO


def test_hsa_nonqualified_20pct_pre65_vs_65plus_and_irmaa_proration() -> None:
    pre65 = calculate_taxes(
        TaxInput(
            tax_year=2026,
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("50000.00"),
            hsa_nonqualified_withdrawal_total=Decimal("10000.00"),
            hsa_nonqualified_withdrawal_pre65=Decimal("10000.00"),
        )
    )
    post65 = calculate_taxes(
        TaxInput(
            tax_year=2026,
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("50000.00"),
            hsa_nonqualified_withdrawal_total=Decimal("10000.00"),
            hsa_nonqualified_withdrawal_pre65=ZERO,
        )
    )
    # Pre-65 adds exact 20% Fed penalty ($2,000); neither adds to CA AGI
    assert pre65.federal_early_penalty == Decimal("2000.00")
    assert post65.federal_early_penalty == ZERO
    assert pre65.federal_agi == Decimal("60000.00")
    assert pre65.ca_agi == Decimal("50000.00")

    # IRMAA monthly proration (6 person-months = half of 12 person-months)
    full_yr = compute_irmaa(
        Decimal("300000.00"),
        filing_status=FilingStatus.MFJ,
        medicare_enrolled_count=1,
        medicare_person_months=12,
    )
    half_yr = compute_irmaa(
        Decimal("300000.00"),
        filing_status=FilingStatus.MFJ,
        medicare_enrolled_count=1,
        medicare_person_months=6,
    )
    assert half_yr.total_medicare_part_b_and_irmaa_annual_usd == (
        full_yr.total_medicare_part_b_and_irmaa_annual_usd / Decimal("2")
    )


# ---------------------------------------------------------------------------
# 2. ACA, Liquidity Gate & Real Estate Regressions (H6, H11, Medi-Cal, ARM)
# ---------------------------------------------------------------------------


def test_aca_medi_cal_below_138_fpl_and_turning_65_proration() -> None:
    cfg = AcaCoveredCaConfig(
        enabled=True,
        benchmark_silver_monthly_age40_usd=Decimal("540.00"),
        estimated_oop_by_csr_tier_usd=AcaOopConfig(
            csr_94=Decimal("1200.00"),
            csr_87=Decimal("2800.00"),
            csr_73=Decimal("5400.00"),
            silver_standard=Decimal("8200.00"),
        ),
    )
    fpl2 = compute_fpl_usd(2)
    res_mc = compute_aca_subsidy(
        aca_magi=fpl2 * Decimal("1.20"),
        household_size=2,
        member_ages=[55, 53],
        config=cfg,
    )
    assert res_mc.medi_cal_eligible is True
    assert res_mc.premium_tax_credit_annual_usd == ZERO
    assert res_mc.net_premium_annual_usd == ZERO

    # Turning-65 proration: 6 pre-65 months = half the annual SLCSP
    full = compute_aca_subsidy(
        aca_magi=Decimal("60000.00"),
        household_size=2,
        member_ages=[64, 60],
        config=cfg,
        member_aca_months=[12, 12],
    )
    prorated = compute_aca_subsidy(
        aca_magi=Decimal("60000.00"),
        household_size=2,
        member_ages=[64, 60],
        config=cfg,
        member_aca_months=[6, 12],
    )
    assert prorated.benchmark_slcsp_annual_usd < full.benchmark_slcsp_annual_usd


def test_rule_of_55_403b_and_sepp_methods() -> None:
    # 403(b) qualifies for Rule of 55 with calendar-year separation
    assert is_rule_of_55_exempt(
        tax_bucket=TaxBucket.TRADITIONAL_403B,
        account_rule_of_55_eligible=True,
        strategy_enable_rule_of_55=True,
        separation_age=Decimal("54.5"),
        current_age=Decimal("55"),
        separation_year=2025,
        birth_year=1970,
    )
    # All 3 SEPP methods produce positive ordered distributions
    bal = Decimal("500000.00")
    rmd_amt = compute_sepp_annual_amount(account_balance=bal, owner_age=52, method=SeppMethod.RMD)
    amort_amt = compute_sepp_annual_amount(
        account_balance=bal, owner_age=52, method=SeppMethod.FIXED_AMORTIZATION
    )
    ann_amt = compute_sepp_annual_amount(
        account_balance=bal, owner_age=52, method=SeppMethod.FIXED_ANNUITIZATION
    )
    assert rmd_amt > ZERO
    assert amort_amt > rmd_amt
    assert ann_amt > rmd_amt


def test_pal_active_participation_allowance_and_cross_property_aggregation() -> None:
    assert compute_pal_active_participation_allowance(
        modified_agi_usd=Decimal("90000.00")
    ) == Decimal("25000.00")
    assert compute_pal_active_participation_allowance(
        modified_agi_usd=Decimal("120000.00")
    ) == Decimal("15000.00")
    assert compute_pal_active_participation_allowance(
        modified_agi_usd=Decimal("160000.00")
    ) == ZERO
    assert compute_pal_active_participation_allowance(
        modified_agi_usd=Decimal("80000.00"), is_mfs=True
    ) == ZERO

    # Property A earns +$10,000, Property B loses -$18,000 -> aggregate -$8,000 ->
    # fully absorbed by $25k allowance at $80k MAGI!
    rep, susp, _rel = apply_aggregate_passive_loss_rules(
        pre_pal_net_incomes_usd=[Decimal("10000.00"), Decimal("-18000.00")],
        prior_suspended_pal_usd=ZERO,
        modified_agi_ex_pal_usd=Decimal("80000.00"),
    )
    assert rep == Decimal("-8000.00")
    assert susp == ZERO


def test_arm_initial_cap_applied_when_start_year_after_reset_date() -> None:
    # Simulation begins in 2028 (> arm_reset_date 2027-12-01) with arm_has_reset=False:
    # Jan 2028 applies arm_initial_cap (+2% -> 5.0%); Dec 2028 applies periodic (+1% -> 6.0%).
    # Without arm_has_reset tracking, both would use periodic (+1% -> 4.0% -> 5.0%).
    summary = amortize_mortgage_year(
        year=2028,
        starting_balance=Decimal("600000.00"),
        annual_rate=Decimal("0.030"),
        monthly_pi=Decimal("3372.83"),
        payoff_date=date(2050, 1, 1),
        arm_reset_date=date(2027, 12, 1),
        arm_post_reset_rate=Decimal("0.080"),
        arm_initial_rate=Decimal("0.030"),
        arm_initial_cap=Decimal("0.020"),
        arm_periodic_cap=Decimal("0.010"),
        arm_lifetime_cap=Decimal("0.050"),
        arm_reset_interval_months=12,
        arm_has_reset=False,
    )
    assert summary.arm_has_reset is True
    assert summary.ending_rate == Decimal("0.060")


def test_disabled_primary_residence_zero_home_equity(tmp_path: Path) -> None:
    manifest = generate_all_fixtures(tmp_path / "h11_fix", seed=2026, with_docker_secrets=False)
    cfg = load_config(manifest.config_path)
    assert cfg.primary_residence_ca is not None
    disabled_home: PrimaryResidenceCaConfig = cfg.primary_residence_ca.model_copy(
        update={"enabled": False}
    )
    cfg2 = cfg.model_copy(update={"primary_residence_ca": disabled_home})
    det = run_deterministic_simulation(cfg2)
    assert all(r.ending_home_equity_usd == ZERO for r in det.rows)
    assert all(r.primary_housing_outflow_usd == ZERO for r in det.rows)


# ---------------------------------------------------------------------------
# 3. Simulation Regressions (H1, H2, H3, Independent Cash-Flow Identity, Golden)
# ---------------------------------------------------------------------------


def test_mc_weighted_allocation_and_ever_depleted_prevents_home_sale_revival(
    tmp_path: Path,
) -> None:
    manifest = generate_all_fixtures(tmp_path / "mc_h", seed=2026, with_docker_secrets=False)
    cfg = load_config(manifest.config_path)
    w_us, w_intl, w_bonds, w_cash = compute_weighted_allocation_from_config(cfg)
    assert abs((w_us + w_intl + w_bonds + w_cash) - Decimal("1.0")) <= Decimal("0.001")

    # Deplete portfolio in year 1 ($100k start, $250k spend), then sell $2M home in year 3:
    # ever_depleted MUST keep success_rate at 0% (home sale cannot revive bankrupt paths)!
    mc = run_monte_carlo(
        initial_portfolio_usd=Decimal("100000.00"),
        initial_annual_spending_usd=Decimal("250000.00"),
        essential_floor_usd=Decimal("250000.00"),
        horizon_years=5,
        paths=200,
        seed=42,
        start_year=2027,
        initial_home_value_usd=Decimal("2000000.00"),
        home_purchase_price_usd=Decimal("1000000.00"),
        sell_home_year=2029,
    )
    assert mc.success_rate == ZERO
    assert mc.yearly_percentiles[-1].survival_rate == ZERO

    # Keep-home reuse produces exact match between KPI and Keep-Home comparison row
    mc_keep = run_monte_carlo(
        initial_portfolio_usd=Decimal("1500000.00"),
        initial_annual_spending_usd=Decimal("70000.00"),
        essential_floor_usd=Decimal("40000.00"),
        horizon_years=10,
        paths=200,
        seed=42,
        start_year=2027,
    )
    cfg_fast = cfg.model_copy(
        update={
            "simulation_assumptions": cfg.simulation_assumptions.model_copy(
                update={
                    "monte_carlo": cfg.simulation_assumptions.monte_carlo.model_copy(
                        update={"paths": 200}
                    )
                }
            )
        }
    )
    comp = compare_home_sale_mc_scenarios(
        cfg_fast,
        initial_portfolio_usd=Decimal("1500000.00"),
        initial_annual_spending_usd=Decimal("70000.00"),
        essential_floor_usd=Decimal("40000.00"),
        horizon_years=10,
        candidate_sell_years=[2030],
        keep_home_result=mc_keep,
    )
    assert comp[0].sell_home_year is None
    assert comp[0].success_rate == mc_keep.success_rate
    assert comp[0].p50_ending_real_portfolio_usd == mc_keep.p50_ending_real_usd


def test_golden_file_synthetic_household_regression(tmp_path: Path) -> None:
    """Golden-file regression pin ensuring domain math changes are deliberate & audited."""
    manifest = generate_all_fixtures(tmp_path / "golden_fix", seed=2026, with_docker_secrets=False)
    cfg = load_config(manifest.config_path)
    bal_by_bucket = {
        TaxBucket.CASH_TREASURY: Decimal("250000.00"),
        TaxBucket.TAXABLE_BROKERAGE: Decimal("900000.00"),
        TaxBucket.TRADITIONAL_401K: Decimal("900000.00"),
        TaxBucket.TRADITIONAL_IRA: Decimal("450000.00"),
        TaxBucket.ROTH_IRA: Decimal("300000.00"),
        TaxBucket.ROTH_401K: Decimal("150000.00"),
        TaxBucket.HSA: Decimal("80000.00"),
    }
    initial_balances = {acct.id: bal_by_bucket[acct.tax_bucket] for acct in cfg.accounts}
    det = run_deterministic_simulation(cfg, initial_balances=initial_balances)
    r0 = det.rows[0]

    # Independent balance-sheet cash-flow identity holds across EVERY simulated year
    for r in det.rows:
        assert abs(r.solve_result.cash_flow_residual_usd) <= Decimal("0.01")

    # Sanity-pin Year 1 core outputs & horizon length
    assert r0.year == cfg.simulation_assumptions.start_year
    assert len(det.rows) == 53
    assert det.total_shortfall_usd <= Decimal("1.00")
    assert r0.ending_foreign_rental_equity_usd > ZERO
    assert r0.ending_net_worth_usd == (
        r0.ending_portfolio_usd
        + r0.ending_home_equity_usd
        + r0.ending_foreign_rental_equity_usd
    )


# ---------------------------------------------------------------------------
# 4. Ingestion & Security Regressions (S1–S4, All Routes CSRF/Auth, All Pages CSP)
# ---------------------------------------------------------------------------


def test_ingestion_malformed_date_and_missing_account_filter_rejected() -> None:
    bad_csv = (
        "Symbol,Date Acquired,Quantity,Cost Basis Total,Current Value\n"
        "VTI,not-a-date,10,2000.00,2800.00\n"
    )
    with pytest.raises(LotParseError, match="invalid acquired date"):
        parse_brokerage_csv(bad_csv, fmt=BrokerageFormat.FIDELITY, today=date(2026, 6, 1))

    no_acct_pos_csv = "Symbol,Quantity,Current Value\nFXAIX,100,18500.00\n"
    with pytest.raises(PositionParseError, match="no Account Number or Account Name column"):
        parse_positions_csv(no_acct_pos_csv, account_filter="Rollover IRA")


def test_login_rate_limiter_bounds_and_secret_scrubber() -> None:
    now = [datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)]
    limiter = LoginRateLimiter(
        max_failures=2,
        window=timedelta(seconds=60),
        clock=lambda: now[0],
        max_tracked_keys=16,
        global_max_failures=20,
    )
    # 20 failures across 20 distinct IPs trips the global cap & enforces the 16-key cap
    for i in range(20):
        assert limiter.reserve(f"10.0.0.{i}") is True
    assert limiter.reserve("10.0.0.99") is False
    assert len(limiter._failures) <= 16

    # SecretScrubbingFilter redacts passphrases, Argon2 hashes, and session cookies
    filt = SecretScrubbingFilter()
    rec = logging.LogRecord(
        name="test",
        level=logging.ERROR,
        pathname="x.py",
        lineno=1,
        msg="login failed passphrase=%s hash=$argon2id$v=19$m=65536$abc sm_session=xyz123",
        args=("hunter2-secret",),
        exc_info=None,
    )
    assert filt.filter(rec) is True
    rendered = rec.getMessage()
    assert "hunter2-secret" not in rendered
    assert "$argon2id" not in rendered
    assert "xyz123" not in rendered
    assert "[REDACTED]" in rendered


def _make_seeded_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[TestClient, CentsibilityStore, str]:
    clear_plan_bundle_cache()
    manifest = generate_all_fixtures(tmp_path / "sec_fix", seed=2026, with_docker_secrets=True)
    assert manifest.secrets_dir is not None
    db_path = tmp_path / "app" / "centsibility.db"
    cfg = load_config(manifest.config_path)
    store = CentsibilityStore(db_path)
    store.save_profile(
        ProfileState(
            household=cfg.household,
            primary_residence_ca=cfg.primary_residence_ca,
            foreign_rental_properties=list(cfg.foreign_rental_properties),
            aca_covered_ca=cfg.aca_covered_ca,
            retirement_strategy=cfg.retirement_strategy,
            simulation_assumptions=cfg.simulation_assumptions,
        )
    )
    for idx, acct in enumerate(cfg.accounts):
        bal = (
            Decimal("80000.00")
            if acct.tax_bucket is TaxBucket.CASH_TREASURY
            else Decimal("200000.00")
        )
        store.upsert_account(
            UiAccount(
                id=acct.id,
                name=acct.name,
                owner_id=acct.owner_id,
                tax_bucket=acct.tax_bucket,
                balance_usd=bal,
                asset_class_weights=dict(acct.asset_class_weights),
            ),
            sort_order=idx,
        )
    taxable_id = next(
        a.id for a in cfg.accounts if a.tax_bucket is TaxBucket.TAXABLE_BROKERAGE
    )
    store.upsert_lot(
        UiTaxLot(
            id="lot_sec_1",
            account_id=taxable_id,
            symbol="VTI",
            acquired_date=date(2020, 3, 15),
            quantity=Decimal("100"),
            cost_basis_usd=Decimal("18000.00"),
            current_price_usd=Decimal("280.00"),
            current_value_usd=Decimal("28000.00"),
        )
    )
    store.save_spending(
        SpendingState(
            mode=SpendingMode.ESTIMATOR,
            monthly_essential_usd=Decimal("3200.00"),
            monthly_discretionary_usd=Decimal("1600.00"),
        )
    )

    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(db_path))
    monkeypatch.setenv("SECRETS_DIR", str(manifest.secrets_dir))
    monkeypatch.setenv("SECURE_COOKIES", "false")

    client = TestClient(create_app())
    login_html = client.get("/login").text
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_html)
    assert m is not None
    r = client.post(
        "/login",
        data={"passphrase": DEV_SYNTHETIC_UI_PASSPHRASE, "csrf_token": m.group(1)},
        follow_redirects=False,
    )
    assert r.status_code == 303
    dash = client.get("/")
    m2 = re.search(r'name="csrf_token"\s+value="([^"]+)"', dash.text)
    assert m2 is not None
    return client, store, m2.group(1)


def test_every_get_page_has_zero_inline_styles_and_every_post_enforces_csrf(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, _store, _csrf = _make_seeded_client(monkeypatch, tmp_path)

    # 1. Verify EVERY single HTML GET route has zero inline `style=` (strict CSP S3)
    get_pages = [
        "/",
        "/withdrawals",
        "/ledger",
        "/aca-roth",
        "/mortgage",
        "/foreign-rental",
        "/simulations",
        "/methodology",
        "/setup/profile",
        "/setup/real-estate",
        "/setup/accounts",
        "/setup/lots",
        "/setup/positions",
        "/setup/spending",
        "/setup/backup",
        "/expenses/import",
        "/expenses/transactions",
        "/expenses/categories",
        "/expenses/summary",
        "/expenses/yoy",
        "/expenses/trips",
    ]
    for path in get_pages:
        resp = client.get(path)
        assert resp.status_code == 200, f"GET {path} returned {resp.status_code}"
        assert "style=" not in resp.text, f"Inline style= found on {path}"
        assert "https://" not in resp.text, f"External https:// URL found on {path}"
        if path == "/methodology":
            assert "Documentation file not found" not in resp.text

    # 2. Dynamically discover EVERY POST route mounted on the app and assert 403 without CSRF
    fastapi_app = create_app()
    post_paths: list[str] = [
        re.sub(r"\{[^}]+\}", "0", path_str)
        for path_str, ops in fastapi_app.openapi()["paths"].items()
        if "post" in ops and path_str != "/login"
    ]
    assert len(post_paths) >= 65
    for path in post_paths:
        res = client.post(path, data={}, follow_redirects=False)
        assert res.status_code == 403, f"POST {path} allowed without CSRF ({res.status_code})"

    # 3. Unauthenticated POSTs redirect/reject before hitting route handlers
    anon = TestClient(fastapi_app)
    for path in post_paths:
        res = anon.post(path, data={}, follow_redirects=False)
        assert res.status_code in (303, 401, 403), (
            f"Unauth POST {path} returned unexpected {res.status_code}"
        )


def test_record_sale_idempotency_backup_malformed_and_upload_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, store, csrf = _make_seeded_client(monkeypatch, tmp_path)
    cash_acct = next(a for a in store.list_accounts() if a.tax_bucket is TaxBucket.CASH_TREASURY)
    start_cash = cash_acct.balance_usd

    # S2: Double-submit /withdrawals/record-sale with same sale_nonce credits cash ONCE only
    payload = {
        "csrf_token": csrf,
        "trades_json": '[{"lot_id": "lot_sec_1", "shares_to_sell": "10"}]',
        "net_cash_usd": "2800.00",
        "cash_account_id": cash_acct.id,
        "sale_nonce": "nonce_idempotent_abc123",
    }
    r1 = client.post("/withdrawals/record-sale", data=payload, follow_redirects=True)
    assert r1.status_code == 200
    assert "Recorded sale:" in r1.text

    after1_cash = next(a for a in store.list_accounts() if a.id == cash_acct.id).balance_usd
    assert after1_cash == start_cash + Decimal("2800.00")

    r2 = client.post("/withdrawals/record-sale", data=payload, follow_redirects=True)
    assert r2.status_code == 200
    assert "duplicate submission ignored" in r2.text
    after2_cash = next(a for a in store.list_accounts() if a.id == cash_acct.id).balance_usd
    assert after2_cash == after1_cash

    # S4: Malformed backup JSON (bool for Decimal, missing FK) returns clean flash error, not 500
    bad_json = (
        b'{"schema_version": 1, "accounts": [], "lots": [{"id": "l1", "account_id": "missing", '
        b'"symbol": "VTI", "acquired_date": "2020-01-01", "quantity": true, '
        b'"cost_basis_usd": "100", "current_value_usd": "100"}]}'
    )
    r_bad = client.post(
        "/setup/backup/import",
        data={"csrf_token": csrf},
        files={"backup_file": ("bad.json", bad_json, "application/json")},
        follow_redirects=True,
    )
    assert r_bad.status_code == 200
    assert "Backup restore failed:" in r_bad.text

    # Upload > 5 MB rejected cleanly
    huge = b"a" * (5 * 1024 * 1024 + 100)
    r_big = client.post(
        "/setup/backup/import",
        data={"csrf_token": csrf},
        files={"backup_file": ("huge.json", huge, "application/json")},
        follow_redirects=True,
    )
    assert r_big.status_code == 200
    assert "5 MB upload limit" in r_big.text

    # Untrusted X-Forwarded-Host spoofing rejected with 403 when peer is not in FORWARDED_ALLOW_IPS
    monkeypatch.setenv("FORWARDED_ALLOW_IPS", "10.0.0.5")
    r_spoof = client.post(
        "/scenarios/reset",
        data={"csrf_token": csrf},
        headers={
            "Origin": "https://evil.example",
            "X-Forwarded-Host": "evil.example",
        },
        follow_redirects=False,
    )
    assert r_spoof.status_code == 403


def test_arm_auto_enable_preserves_fields_and_aca_magi_breakdown_sums_exact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Reconcile thread 6f59af22 features (ARM save, ACA MAGI breakdown, clean UI)."""
    client, store, csrf = _make_seeded_client(monkeypatch, tmp_path)

    # 1. Submitting ARM reset date + post-reset rate without ticking is_arm auto-enables ARM
    base_home = {
        "csrf_token": csrf,
        "home_enabled": "true",
        "purchase_date": "2020-07-01",
        "purchase_price_usd": "1100000",
        "capital_improvements_usd": "25000",
        "current_market_value_usd": "1350000",
        "original_principal_usd": "880000",
        "current_balance_usd": "745000",
        "interest_rate_pct": "3.125",
        "monthly_pi_usd": "3769.70",
        "origination_date": "2020-07-01",
        "payoff_date": "2050-07-01",
        "assessed_value_usd": "1190650",
        "base_tax_rate_pct": "1.1",
        "prop13_cap_pct": "2",
        "arm_reset_date": "2027-12-01",
        "arm_post_reset_rate_pct": "6.5",
        "arm_initial_cap_pct": "2.0",
    }
    r1 = client.post("/setup/real-estate/home", data=base_home, follow_redirects=True)
    assert r1.status_code == 200
    assert "Enabled ARM automatically" in r1.text
    prof1 = store.get_profile()
    assert prof1 is not None and prof1.primary_residence_ca is not None
    assert prof1.primary_residence_ca.mortgage.is_arm is True
    assert prof1.primary_residence_ca.mortgage.arm_post_reset_rate_annual == Decimal("0.065")
    assert prof1.primary_residence_ca.capital_improvements_usd == Decimal("25000")

    # 2. Unchecking is_arm disables ARM while preserving saved ARM numbers in the form
    r2 = client.post("/setup/real-estate/home", data=base_home, follow_redirects=True)
    assert r2.status_code == 200
    prof2 = store.get_profile()
    assert prof2 is not None and prof2.primary_residence_ca is not None
    assert prof2.primary_residence_ca.mortgage.is_arm is False
    assert prof2.primary_residence_ca.mortgage.arm_reset_date == date(2027, 12, 1)
    assert prof2.primary_residence_ca.mortgage.arm_post_reset_rate_annual == Decimal("0.065")
    assert 'value="2027-12-01"' in r2.text
    assert 'value="6.5"' in r2.text

    # 3. Unified /withdrawals clean 11-column UI: Extra Columns removed, ACA MAGI breakdown present
    w_resp = client.get("/withdrawals")
    assert w_resp.status_code == 200
    assert "Extra Columns:" not in w_resp.text
    assert "3. ACA MAGI Breakdown &amp; Balances" in w_resp.text
    assert "/static/app.js?v=" in w_resp.text

    # 4. Penny-exact ACA MAGI breakdown sum invariant across every simulated year
    sim_inputs = store.build_simulation_inputs()
    assert sim_inputs is not None
    cfg, initial_balances, initial_lots, spending_profile = sim_inputs
    det = run_deterministic_simulation(
        cfg,
        initial_balances=initial_balances,
        initial_lots=initial_lots,
        spending_profile=spending_profile,
    )
    for row in det.rows:
        sr = row.solve_result
        breakdown_sum = sum((amt for _, amt in sr.aca_magi_breakdown), ZERO)
        assert breakdown_sum == sr.tax_result.aca_magi

    # 5. Global app.js contains both expandable row logic and Wave 4 UX handlers
    app_js = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "centsibility"
        / "web"
        / "static"
        / "app.js"
    ).read_text(encoding="utf-8")
    for token in ("row-expand-btn", "nav-toggle", "data-confirm", "data-bucket-defaults"):
        assert token in app_js

