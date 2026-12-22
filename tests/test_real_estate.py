"""Edge-case unit tests for CA Primary Residence and Foreign Rental Property engines."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from centsibility.config import InflationCurve, PrimaryHelocConfig, load_config
from centsibility.domain.real_estate import (
    ForeignRentalState,
    PrimaryResidenceState,
    amortize_heloc_year,
    building_depreciable_basis_usd,
    compute_ads_depreciation_year,
    compute_monthly_housing_summary,
    compute_sec988_mortgage_fx_gain_loss,
    simulate_foreign_rental_year,
    simulate_primary_residence_year,
)
from centsibility.simulation.deterministic import run_deterministic_simulation


def _example_cfg():
    return load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")


def test_primary_ca_residence_separate_inflation_curves_and_hard_payoff() -> None:
    cfg = _example_cfg().primary_residence_ca
    assert cfg is not None

    # High CPI = 5.0%: Prop 13 MUST cap assessed value growth at 2.0%, P&I stays 0% inflation,
    # insurance & maintenance grow at CPI + 1.5% = 6.5%.
    state = PrimaryResidenceState.from_config(cfg)
    y1 = simulate_primary_residence_year(
        year=2027, cfg=cfg, state=state, cpi_annual=Decimal("0.05")
    )
    y2 = simulate_primary_residence_year(
        year=2028, cfg=cfg, state=y1.ending_state, cpi_annual=Decimal("0.05")
    )

    assert y1.mortgage_pi_usd == y2.mortgage_pi_usd == Decimal("45236.40")  # 3769.70 * 12 (0% inf)
    assert y1.ending_state.assessed_value_usd == Decimal("1214463.00")  # 1,190,650 * 1.02 (capped!)
    assert y1.ending_state.annual_insurance_usd == Decimal("3834.00")  # 3,600 * 1.065

    # Low CPI = 1.0%: Prop 13 grows at min(1.0%, 2.0%) = 1.0%
    y1_low = simulate_primary_residence_year(
        year=2027, cfg=cfg, state=state, cpi_annual=Decimal("0.01")
    )
    assert y1_low.ending_state.assessed_value_usd == Decimal("1202556.50")

    # Hard payoff end_date (2050-07-01): 2050 pays 7 months and hits $0; 2051 pays $0.00 P&I
    near_payoff_state = PrimaryResidenceState(
        mortgage_balance_usd=Decimal("26000.00"),
        assessed_value_usd=state.assessed_value_usd,
        parcel_assessments_usd=state.parcel_assessments_usd,
        annual_insurance_usd=state.annual_insurance_usd,
        annual_maintenance_usd=state.annual_maintenance_usd,
    )
    y2050 = simulate_primary_residence_year(
        year=2050, cfg=cfg, state=near_payoff_state, cpi_annual=Decimal("0.025")
    )
    assert y2050.ending_state.mortgage_balance_usd == Decimal("0.00")
    y2051 = simulate_primary_residence_year(
        year=2051, cfg=cfg, state=y2050.ending_state, cpi_annual=Decimal("0.025")
    )
    assert y2051.mortgage_pi_usd == Decimal("0.00")
    assert y2051.mortgage_interest_usd == Decimal("0.00")


def test_foreign_rental_dual_ads_depreciation_excludes_land() -> None:
    cfg = _example_cfg().foreign_rental_properties[0]
    # (350,000 + 18,000) * (1 - 0.25 land) * 1.19 FX = 276,000 EUR * 1.19 = $328,440.00 building
    basis = building_depreciable_basis_usd(cfg)
    assert basis == Decimal("328440.00")

    # Full intermediate year (2026): Fed 30-yr = 328,440 / 30 = 10,948.00; CA 40-yr = 8,211.00
    fed_full = compute_ads_depreciation_year(
        tax_year=2026,
        placed_in_service_date=cfg.placed_in_service_date,
        depreciable_basis_usd=basis,
        recovery_years=30,
    )
    ca_full = compute_ads_depreciation_year(
        tax_year=2026,
        placed_in_service_date=cfg.placed_in_service_date,
        depreciable_basis_usd=basis,
        recovery_years=40,
    )
    assert fed_full == Decimal("10948.00")
    assert ca_full == Decimal("8211.00")

    # Mid-month convention check: sum across all 31 calendar years (2021..2051) recovers full basis
    total_fed_recovered = sum(
        (
            compute_ads_depreciation_year(
                tax_year=y,
                placed_in_service_date=date(2021, 3, 1),
                depreciable_basis_usd=basis,
                recovery_years=30,
            )
            for y in range(2021, 2052)
        ),
        Decimal("0.00"),
    )
    assert abs(total_fed_recovered - basis) <= Decimal("0.05")


def test_foreign_rental_cash_flow_vs_schedule_e_and_divergent_pals() -> None:
    cfg = _example_cfg().foreign_rental_properties[0]
    state = ForeignRentalState.from_config(cfg)

    res = simulate_foreign_rental_year(
        year=2027,
        cfg=cfg,
        state=state,
        fx_usd_per_native=Decimal("1.0800"),
    )

    # Cash flow deducts P&I + OpEx + Foreign Tax (no depreciation)
    expected_cf_native = (
        res.effective_rent_native
        - res.mortgage_pi_native
        - res.opex_native
        - res.foreign_income_tax_native
    )
    assert res.net_cash_flow_native == expected_cf_native
    # Schedule E uses Interest ONLY + ADS Depreciation -> Fed and CA diverge by exact ADS spread!
    assert res.ads_depreciation_fed_usd > res.ads_depreciation_ca_usd
    assert (
        res.schedule_e_pre_pal_ca_usd - res.schedule_e_pre_pal_fed_usd
        == res.ads_depreciation_fed_usd - res.ads_depreciation_ca_usd
    )

    # Force a low-FX year where Fed pre-PAL is negative while CA pre-PAL is smaller loss/profit
    # -> Fed and CA suspended Form 8582 PAL carryforwards diverge cleanly
    low_rent_state = ForeignRentalState(
        mortgage_balance_native=state.mortgage_balance_native,
        monthly_gross_rent_native=Decimal("1600.00"),
        annual_opex_native=Decimal("4500.00"),
        federal_pal_suspended_usd=Decimal("0.00"),
        california_pal_suspended_usd=Decimal("0.00"),
        accumulated_depr_fed_usd=Decimal("0.00"),
        accumulated_depr_ca_usd=Decimal("0.00"),
    )
    loss_yr = simulate_foreign_rental_year(
        year=2027,
        cfg=cfg,
        state=low_rent_state,
        fx_usd_per_native=Decimal("1.0800"),
    )
    assert loss_yr.schedule_e_pre_pal_fed_usd < Decimal("0.00")
    assert loss_yr.schedule_e_reportable_fed_usd == Decimal("0.00")  # Suspended under Form 8582
    assert loss_yr.ending_state.federal_pal_suspended_usd == abs(loss_yr.schedule_e_pre_pal_fed_usd)
    assert (
        loss_yr.ending_state.federal_pal_suspended_usd
        > loss_yr.ending_state.california_pal_suspended_usd
    )

    # Disposition releases all suspended PALs
    sale_yr = simulate_foreign_rental_year(
        year=2028,
        cfg=cfg,
        state=loss_yr.ending_state,
        fx_usd_per_native=Decimal("1.0800"),
        is_disposition=True,
    )
    assert sale_yr.pal_released_fed_usd == loss_yr.ending_state.federal_pal_suspended_usd
    assert sale_yr.ending_state.federal_pal_suspended_usd == Decimal("0.00")
    assert sale_yr.ending_state.california_pal_suspended_usd == Decimal("0.00")
    assert any("sale/disposition" in w for w in sale_yr.sec988_warnings)


def test_irc_section_988_gain_and_loss_warnings() -> None:
    # Borrowed at 1.19 USD/EUR, repaid 10,000 EUR at 1.08 -> ordinary FX GAIN of $1,100.00
    gain = compute_sec988_mortgage_fx_gain_loss(
        principal_paid_native=Decimal("10000.00"),
        origination_fx_usd_per_native=Decimal("1.1900"),
        payment_fx_usd_per_native=Decimal("1.0800"),
    )
    assert gain == Decimal("1100.00")

    # Borrowed at 1.19 USD/EUR, repaid 10,000 EUR at 1.30 -> ordinary FX LOSS of -$1,100.00
    loss = compute_sec988_mortgage_fx_gain_loss(
        principal_paid_native=Decimal("10000.00"),
        origination_fx_usd_per_native=Decimal("1.1900"),
        payment_fx_usd_per_native=Decimal("1.3000"),
    )
    assert loss == Decimal("-1100.00")

    cfg = _example_cfg().foreign_rental_properties[0]
    state = ForeignRentalState.from_config(cfg)
    # Scheduled principal ~7,500 EUR * (1.19 - 1.08) ~ $825 > $500 warning threshold
    res_warn = simulate_foreign_rental_year(
        year=2027, cfg=cfg, state=state, fx_usd_per_native=Decimal("1.0800")
    )
    assert res_warn.sec988_fx_gain_loss_usd > Decimal("500.00")
    assert len(res_warn.sec988_warnings) == 1
    assert "gain" in res_warn.sec988_warnings[0]

    # At origination FX (1.19) -> $0 Sec 988 gain/loss and no warning
    res_zero = simulate_foreign_rental_year(
        year=2027, cfg=cfg, state=state, fx_usd_per_native=Decimal("1.1900")
    )
    assert res_zero.sec988_fx_gain_loss_usd == Decimal("0.00")
    assert res_zero.sec988_warnings == ()


def test_primary_heloc_amortization_deductibility_and_equity_impact() -> None:
    base_cfg = _example_cfg()
    assert base_cfg.primary_residence_ca is not None

    # 1) Interest-only draw period with $0 extra payment keeps principal unchanged
    heloc_io = PrimaryHelocConfig(
        enabled=True,
        credit_limit_usd=Decimal("200000.00"),
        current_balance_usd=Decimal("60000.00"),
        interest_rate_annual=Decimal("0.08"),
        monthly_payment_usd=Decimal("0.00"),
        interest_only_until_date=date(2027, 12, 31),
        payoff_date=date(2032, 12, 31),
        used_for_home_improvement=True,
    )
    io_res = amortize_heloc_year(
        year=2027, starting_balance=heloc_io.current_balance_usd, cfg=heloc_io
    )
    assert io_res.annual_principal == Decimal("0.00")
    assert io_res.ending_balance == Decimal("60000.00")
    assert io_res.annual_pi == io_res.annual_interest == Decimal("4800.00")

    # 2) Post-IO amortization with $1,500/mo reduces principal cleanly
    heloc_amort = heloc_io.model_copy(update={"monthly_payment_usd": Decimal("1500.00")})
    am_res = amortize_heloc_year(
        year=2028, starting_balance=io_res.ending_balance, cfg=heloc_amort
    )
    assert am_res.annual_principal > Decimal("0.00")
    assert am_res.ending_balance < io_res.ending_balance
    assert am_res.annual_pi == am_res.annual_interest + am_res.annual_principal

    # 3) Home-improvement HELOC adds deductible interest up to remaining Fed $750k / CA $1M cap;
    #    non-home-improvement HELOC adds $0 deductible interest (post-TCJA) while still in outflow.
    low_mort_home = base_cfg.primary_residence_ca.model_copy(
        update={
            "mortgage": base_cfg.primary_residence_ca.mortgage.model_copy(
                update={"current_balance_usd": Decimal("500000.00")}
            ),
            "heloc": heloc_io,
        }
    )
    home_non_ded = low_mort_home.model_copy(
        update={"heloc": heloc_io.model_copy(update={"used_for_home_improvement": False})}
    )

    res_ded = simulate_primary_residence_year(
        year=2027,
        cfg=low_mort_home,
        state=PrimaryResidenceState.from_config(low_mort_home),
        cpi_annual=Decimal("0.025"),
    )
    res_non = simulate_primary_residence_year(
        year=2027,
        cfg=home_non_ded,
        state=PrimaryResidenceState.from_config(home_non_ded),
        cpi_annual=Decimal("0.025"),
    )
    assert res_ded.heloc_payment_usd == Decimal("4800.00")
    assert res_ded.total_housing_cash_outflow_usd == res_non.total_housing_cash_outflow_usd
    assert res_ded.deductible_interest_fed_usd == (
        res_non.deductible_interest_fed_usd + Decimal("4800.00")
    )
    assert res_ded.deductible_interest_ca_usd == (
        res_non.deductible_interest_ca_usd + Decimal("4800.00")
    )

    # 4) Deterministic simulation reduces ending_home_equity_usd by remaining HELOC balance
    cfg_with_heloc = base_cfg.model_copy(update={"primary_residence_ca": low_mort_home})
    cfg_no_heloc = base_cfg.model_copy(
        update={"primary_residence_ca": low_mort_home.model_copy(update={"heloc": None})}
    )
    sim_heloc = run_deterministic_simulation(cfg_with_heloc, end_year_override=2027)
    sim_plain = run_deterministic_simulation(cfg_no_heloc, end_year_override=2027)
    assert sim_heloc.rows[0].ending_home_equity_usd == (
        sim_plain.rows[0].ending_home_equity_usd - Decimal("60000.00")
    )


def test_monthly_housing_summary_primary_heloc_and_rentals() -> None:
    # 1) Empty configuration produces all zeros
    empty = compute_monthly_housing_summary(None, ())
    assert empty.has_any_housing is False
    assert empty.net_housing_monthly_usd == Decimal("0.00")
    assert empty.gross_housing_outflow_monthly_usd == Decimal("0.00")

    # 2) Primary + amortizing HELOC + cash-flow-positive rental
    cfg = _example_cfg()
    assert cfg.primary_residence_ca is not None
    heloc = PrimaryHelocConfig(
        enabled=True,
        credit_limit_usd=Decimal("200000.00"),
        current_balance_usd=Decimal("45000.00"),
        interest_rate_annual=Decimal("0.075"),
        monthly_payment_usd=Decimal("900.00"),
        used_for_home_improvement=True,
    )
    home = cfg.primary_residence_ca.model_copy(update={"heloc": heloc})
    summary = compute_monthly_housing_summary(home, cfg.foreign_rental_properties)

    assert summary.has_any_housing is True
    # Primary: P&I $3,769.70 + Tax $1,212.26 + Ins $300.00 + Maint $791.67 = $6,073.63
    assert summary.primary.mortgage_pi_monthly_usd == Decimal("3769.70")
    assert summary.primary.property_tax_monthly_usd == Decimal("1212.26")
    assert summary.primary.insurance_monthly_usd == Decimal("300.00")
    assert summary.primary.maintenance_monthly_usd == Decimal("791.67")
    assert summary.primary_monthly_usd == Decimal("6073.63")

    # HELOC: $45k * 7.5% / 12 = $281.25 interest + $618.75 principal = $900.00
    assert summary.heloc.monthly_interest_usd == Decimal("281.25")
    assert summary.heloc.monthly_principal_usd == Decimal("618.75")
    assert summary.heloc_monthly_usd == Decimal("900.00")

    # Rental (Lisbon Flat): positive net CF -> $0 out-of-pocket added to net housing spend
    assert len(summary.rentals) == 1
    rental_b = summary.rentals[0]
    assert rental_b.gross_outflow_monthly_usd > Decimal("0.00")
    assert rental_b.net_cash_flow_monthly_usd > Decimal("0.00")
    assert summary.rental_net_out_of_pocket_monthly_usd == Decimal("0.00")
    assert summary.net_housing_monthly_usd == Decimal("6973.63")
    assert summary.gross_housing_outflow_monthly_usd == (
        summary.primary_monthly_usd
        + summary.heloc_monthly_usd
        + summary.rental_gross_outflow_monthly_usd
    )

    # 3) Interest-only HELOC ($0 payment entered) still models accrued monthly interest,
    #    and a cash-flow-negative rental adds its monthly shortfall into net housing spend.
    heloc_io = heloc.model_copy(update={"monthly_payment_usd": Decimal("0.00")})
    paid_off_home = home.model_copy(
        update={
            "mortgage": home.mortgage.model_copy(update={"current_balance_usd": Decimal("0.00")}),
            "heloc": heloc_io,
        }
    )
    neg_rental = cfg.foreign_rental_properties[0].model_copy(
        update={
            "operations": cfg.foreign_rental_properties[0].operations.model_copy(
                update={"monthly_gross_rent_native": Decimal("1000.00")}
            )
        }
    )
    neg_summary = compute_monthly_housing_summary(paid_off_home, [neg_rental])

    assert neg_summary.primary.mortgage_pi_monthly_usd == Decimal("0.00")
    assert neg_summary.heloc.monthly_interest_usd == Decimal("281.25")
    assert neg_summary.heloc.monthly_principal_usd == Decimal("0.00")
    assert neg_summary.heloc_monthly_usd == Decimal("281.25")
    assert neg_summary.rental_net_cash_flow_monthly_usd < Decimal("0.00")
    assert neg_summary.rental_net_out_of_pocket_monthly_usd == abs(
        neg_summary.rental_net_cash_flow_monthly_usd
    )
    assert neg_summary.net_housing_monthly_usd == (
        neg_summary.primary_monthly_usd
        + neg_summary.heloc_monthly_usd
        + neg_summary.rental_net_out_of_pocket_monthly_usd
    )


def test_arm_dec_2027_reset_reamortization_and_zero_housing_inflation() -> None:
    base_home = _example_cfg().primary_residence_ca
    assert base_home is not None

    # Configure ARM resetting in Dec 2027 from 3.125% to 6.50% with 2.0% initial cap (caps at 5.125%
    # in Dec 2027, then steps to 6.50% on Dec 2028 periodic reset) + disable carrying-cost inflation
    arm_home = base_home.model_copy(
        update={
            "mortgage": base_home.mortgage.model_copy(
                update={
                    "is_arm": True,
                    "arm_reset_date": date(2027, 12, 1),
                    "arm_post_reset_rate_annual": Decimal("0.065"),
                    "arm_initial_cap": Decimal("0.02"),
                    "arm_periodic_cap": Decimal("0.02"),
                    "arm_lifetime_cap": Decimal("0.05"),
                    "arm_reset_interval_months": 12,
                }
            ),
            "property_tax": base_home.property_tax.model_copy(
                update={
                    "prop13_annual_cap": Decimal("0"),
                    "assessments_inflation_curve": InflationCurve.FIXED,
                }
            ),
            "insurance_and_maintenance": base_home.insurance_and_maintenance.model_copy(
                update={"inflate_with_cpi": False}
            ),
        }
    )

    st = PrimaryResidenceState.from_config(arm_home)
    y2027 = simulate_primary_residence_year(
        year=2027, cfg=arm_home, state=st, cpi_annual=Decimal("0.05")
    )
    y2028 = simulate_primary_residence_year(
        year=2028, cfg=arm_home, state=y2027.ending_state, cpi_annual=Decimal("0.05")
    )
    y2029 = simulate_primary_residence_year(
        year=2029, cfg=arm_home, state=y2028.ending_state, cpi_annual=Decimal("0.05")
    )

    # Dec 2027 first reset is capped by +2% initial cap: 3.125% -> 5.125%
    assert y2027.ending_state.mortgage_rate_annual == Decimal("0.05125")
    assert y2027.ending_state.mortgage_monthly_pi_usd is not None
    assert y2027.ending_state.mortgage_monthly_pi_usd > arm_home.mortgage.monthly_pi_usd

    # Dec 2028 second reset reaches target 6.50% (within +2% periodic cap and +5% lifetime cap)
    assert y2028.ending_state.mortgage_rate_annual == Decimal("0.065")
    assert y2029.mortgage_pi_usd > y2028.mortgage_pi_usd > y2027.mortgage_pi_usd

    # With housing inflation disabled, tax/insurance/maintenance stay flat despite 5% CPI
    assert y2027.property_tax_usd == y2028.property_tax_usd == y2029.property_tax_usd
    assert y2027.insurance_usd == y2028.insurance_usd == y2029.insurance_usd
    assert y2027.maintenance_usd == y2028.maintenance_usd == y2029.maintenance_usd

    # Spending summary surfaces ARM reset metadata and estimated post-reset monthly P&I
    summary = compute_monthly_housing_summary(arm_home, ())
    assert summary.primary.is_arm is True
    assert summary.primary.arm_reset_date == date(2027, 12, 1)
    assert summary.primary.arm_post_reset_rate_annual == Decimal("0.05125")
    assert summary.primary.arm_est_post_reset_pi_monthly_usd is not None
    assert (
        summary.primary.arm_est_post_reset_pi_monthly_usd
        > summary.primary.mortgage_pi_monthly_usd
    )
