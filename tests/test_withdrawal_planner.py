"""Unit tests for the actionable Lot-by-Lot Cash-Buffer Withdrawal Planner."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from centsibility.config import (
    AcaCoveredCaConfig,
    AcaOopConfig,
    CaPropertyTaxConfig,
    FilingStatus,
    GuardrailsConfig,
    HouseholdConfig,
    HouseholdMemberConfig,
    InsuranceMaintenanceConfig,
    MonteCarloConfig,
    PrimaryHelocConfig,
    PrimaryMortgageConfig,
    PrimaryResidenceCaConfig,
    RetirementStrategyConfig,
    SimulationAssumptionsConfig,
    SocialSecurityConfig,
    TaxBucket,
    WithdrawalOrderConfig,
)
from centsibility.domain.withdrawal_planner import (
    WithdrawalPlanStrategy,
    plan_cash_buffer_withdrawal,
)
from centsibility.storage.models import (
    ProfileState,
    SpendingMode,
    SpendingState,
    UiAccount,
    UiTaxLot,
)


def _sample_profile(*, with_heloc: bool = False) -> ProfileState:
    heloc = (
        PrimaryHelocConfig(
            enabled=True,
            credit_limit_usd=Decimal("200000"),
            current_balance_usd=Decimal("50000"),
            interest_rate_annual=Decimal("0.075"),
            monthly_payment_usd=Decimal("1000"),
            used_for_home_improvement=True,
        )
        if with_heloc
        else None
    )
    return ProfileState(
        household=HouseholdConfig(
            filing_status=FilingStatus.MFJ,
            state="CA",
            ca_rating_area=7,
            household_size=2,
            members=[
                HouseholdMemberConfig(
                    id="primary",
                    birth_date=date(1982, 5, 15),
                    retirement_date=date(2034, 6, 1),
                    social_security=SocialSecurityConfig(
                        eligible=True, claiming_age=70, pia_monthly_usd=Decimal("3000")
                    ),
                ),
                HouseholdMemberConfig(
                    id="spouse",
                    birth_date=date(1984, 9, 20),
                    retirement_date=date(2034, 6, 1),
                    social_security=SocialSecurityConfig(
                        eligible=True, claiming_age=67, pia_monthly_usd=Decimal("2400")
                    ),
                ),
            ],
        ),
        primary_residence_ca=PrimaryResidenceCaConfig(
            enabled=True,
            purchase_date=date(2020, 7, 1),
            purchase_price_usd=Decimal("1000000"),
            current_market_value_usd=Decimal("1200000"),
            mortgage=PrimaryMortgageConfig(
                original_principal_usd=Decimal("800000"),
                current_balance_usd=Decimal("650000"),
                interest_rate_annual=Decimal("0.0325"),
                monthly_pi_usd=Decimal("3000"),
                origination_date=date(2020, 7, 1),
                payoff_date=date(2050, 7, 1),
            ),
            heloc=heloc,
            property_tax=CaPropertyTaxConfig(
                current_assessed_value_usd=Decimal("1000000"),
                base_tax_rate=Decimal("0.011"),
            ),
            insurance_and_maintenance=InsuranceMaintenanceConfig(
                annual_insurance_usd=Decimal("2400"),
                annual_maintenance_usd=Decimal("6000"),
            ),
        ),
        aca_covered_ca=AcaCoveredCaConfig(
            enabled=True,
            benchmark_silver_monthly_age40_usd=Decimal("540"),
            target_fpl_ceiling_pct=Decimal("3.90"),
            estimated_oop_by_csr_tier_usd=AcaOopConfig(
                csr_94=Decimal("1200"),
                csr_87=Decimal("2800"),
                csr_73=Decimal("5400"),
                silver_standard=Decimal("8200"),
            ),
        ),
        retirement_strategy=RetirementStrategyConfig(
            withdrawal_order=WithdrawalOrderConfig(
                pre_59_5_magi_fill=["taxable_gains", "roth_conversion"],
                pre_59_5_zero_magi_cash=["cash_treasury", "taxable_basis"],
                post_59_5_priority=["rmd_mandatory", "cash_treasury", "taxable_brokerage"],
            ),
            guardrails=GuardrailsConfig(
                initial_withdrawal_rate=Decimal("0.04"),
                upper_guardrail_factor=Decimal("1.20"),
                lower_guardrail_factor=Decimal("0.80"),
                adjustment_pct=Decimal("0.10"),
            ),
        ),
        simulation_assumptions=SimulationAssumptionsConfig(
            start_year=2027,
            cpi_annual=Decimal("0.025"),
            expected_returns_nominal={
                "us_equity": Decimal("0.075"),
                "cash_treasury": Decimal("0.035"),
            },
            monte_carlo=MonteCarloConfig(
                paths=500, seed=42, volatilities={"us_equity": Decimal("0.16")}
            ),
        ),
    )


def _sample_accounts_and_lots() -> tuple[list[UiAccount], list[UiTaxLot]]:
    accounts = [
        UiAccount(
            id="cash_buf",
            name="Treasury Buffer",
            owner_id="primary",
            tax_bucket=TaxBucket.CASH_TREASURY,
            balance_usd=Decimal("20000.00"),
            asset_class_weights={"cash_treasury": Decimal("1")},
        ),
        UiAccount(
            id="brok_1",
            name="Joint Brokerage",
            owner_id="primary",
            tax_bucket=TaxBucket.TAXABLE_BROKERAGE,
            balance_usd=Decimal("300000.00"),
            asset_class_weights={"us_equity": Decimal("1")},
        ),
    ]
    lots = [
        # 1) Loss lot (VXUS): basis $35k, value $30k -> -$5k loss
        UiTaxLot(
            id="lot_loss",
            account_id="brok_1",
            symbol="VXUS",
            lot_number="L-LOSS",
            acquired_date=date(2023, 2, 1),
            quantity=Decimal("500"),
            cost_basis_usd=Decimal("35000.00"),
            current_price_usd=Decimal("60.00"),
            current_value_usd=Decimal("30000.00"),
        ),
        # 2) LT high-basis lot (VTI): basis $45k, value $50k (90% basis)
        UiTaxLot(
            id="lot_lt_high",
            account_id="brok_1",
            symbol="VTI",
            lot_number="L-VTI-HI",
            acquired_date=date(2022, 5, 1),
            quantity=Decimal("200"),
            cost_basis_usd=Decimal("45000.00"),
            current_price_usd=Decimal("250.00"),
            current_value_usd=Decimal("50000.00"),
        ),
        # 3) LT low-basis concentrated stock (AMZN): basis $20k, value $100k (20% basis)
        UiTaxLot(
            id="lot_amzn_old",
            account_id="brok_1",
            symbol="AMZN",
            lot_number="L-AMZN-1",
            acquired_date=date(2019, 3, 1),
            quantity=Decimal("500"),
            cost_basis_usd=Decimal("20000.00"),
            current_price_usd=Decimal("200.00"),
            current_value_usd=Decimal("100000.00"),
        ),
        # 4) Near-long-term ST lot (QQQ): acquired 2025-07-01, sale 2026-06-15 -> 17 days to LT
        UiTaxLot(
            id="lot_st_near",
            account_id="brok_1",
            symbol="QQQ",
            lot_number="L-QQQ-ST",
            acquired_date=date(2025, 7, 1),
            quantity=Decimal("100"),
            cost_basis_usd=Decimal("40000.00"),
            current_price_usd=Decimal("500.00"),
            current_value_usd=Decimal("50000.00"),
        ),
    ]
    return accounts, lots


def test_tax_aca_optimized_order_wash_sale_and_heloc_buffer_sizing() -> None:
    accounts, lots = _sample_accounts_and_lots()
    spending = SpendingState(
        mode=SpendingMode.ESTIMATOR,
        monthly_essential_usd=Decimal("4000"),
        monthly_discretionary_usd=Decimal("1000"),
    )
    plan_no_heloc = plan_cash_buffer_withdrawal(
        profile=_sample_profile(with_heloc=False),
        accounts=accounts,
        lots=lots,
        spending=spending,
        target_buffer_months=12,
        sale_date=date(2026, 6, 15),
    )
    plan_with_heloc = plan_cash_buffer_withdrawal(
        profile=_sample_profile(with_heloc=True),
        accounts=accounts,
        lots=lots,
        spending=spending,
        target_buffer_months=12,
        sale_date=date(2026, 6, 15),
    )
    # HELOC adds $1,000/mo to monthly spending buffer requirement
    assert plan_with_heloc.monthly_spending_usd == (
        plan_no_heloc.monthly_spending_usd + Decimal("1000.00")
    )

    # Tax & ACA Optimized must pick loss lot first, then LT high-basis VTI before low-basis AMZN
    assert [t.lot_id for t in plan_no_heloc.trades[:2]] == ["lot_loss", "lot_lt_high"]
    assert any("Wash-sale reminder" in w for w in plan_no_heloc.warnings)
    # With tax gross-up enabled, net cash covers target raise within $1 rounding tolerance
    assert abs(
        plan_no_heloc.net_cash_to_buffer_usd - plan_no_heloc.target_net_cash_to_raise_usd
    ) <= Decimal("2.00")


def test_concentrated_derisk_fifo_tax_grossup_and_near_lt_aca_warnings() -> None:
    accounts, lots = _sample_accounts_and_lots()
    spending = SpendingState(
        mode=SpendingMode.ESTIMATOR, monthly_essential_usd=Decimal("5000")
    )

    # Concentrated de-risk prioritizes AMZN first despite lower basis ratio
    derisk = plan_cash_buffer_withdrawal(
        profile=_sample_profile(),
        accounts=accounts,
        lots=lots,
        spending=spending,
        custom_raise_usd=Decimal("60000"),
        sale_date=date(2026, 6, 15),
        strategy=WithdrawalPlanStrategy.CONCENTRATED_DERISK,
        priority_symbol="AMZN",
        ytd_ordinary_income_usd=Decimal("80000"),
        gross_up_for_tax=True,
    )
    assert derisk.trades[0].symbol == "AMZN"
    assert derisk.est_total_tax_delta_usd > Decimal("0.00")
    assert derisk.total_gross_proceeds_usd > Decimal("60000.00")
    assert derisk.net_cash_to_buffer_usd >= Decimal("59999.00")
    assert derisk.aca_headroom_remaining_usd is not None
    assert derisk.aca_headroom_remaining_usd < Decimal("0.00")
    assert any("exceeds your ACA target ceiling" in w for w in derisk.warnings)

    # FIFO selects oldest lot (2019 AMZN) first
    fifo = plan_cash_buffer_withdrawal(
        profile=_sample_profile(),
        accounts=accounts,
        lots=lots,
        spending=spending,
        custom_raise_usd=Decimal("25000"),
        sale_date=date(2026, 6, 15),
        strategy=WithdrawalPlanStrategy.FIFO,
        gross_up_for_tax=False,
    )
    assert fifo.trades[0].lot_id == "lot_amzn_old"

    # Raising $200k forces dipping into the near-LT QQQ lot -> triggers near-LT warning
    big_plan = plan_cash_buffer_withdrawal(
        profile=_sample_profile(),
        accounts=accounts,
        lots=lots,
        spending=spending,
        custom_raise_usd=Decimal("195000"),
        sale_date=date(2026, 6, 15),
        gross_up_for_tax=False,
    )
    assert any("turns Long-Term in" in w for w in big_plan.warnings)


def test_gain_neutral_pairs_losses_with_winners_and_avoids_duplicates() -> None:
    accounts, lots = _sample_accounts_and_lots()
    spending = SpendingState(
        mode=SpendingMode.ESTIMATOR, monthly_essential_usd=Decimal("5000")
    )

    # VXUS has -$5k loss on $30k (1/6 loss rate); AMZN has +$80k gain on $100k (80% gain rate).
    # Pairing them for $35k cash should yield ~$0 net realized gain/loss and $0 tax.
    plan = plan_cash_buffer_withdrawal(
        profile=_sample_profile(),
        accounts=accounts,
        lots=lots,
        spending=spending,
        custom_raise_usd=Decimal("35000"),
        sale_date=date(2026, 6, 15),
        strategy=WithdrawalPlanStrategy.GAIN_NEUTRAL,
        gross_up_for_tax=True,
    )
    lot_ids = [t.lot_id for t in plan.trades]
    assert len(lot_ids) == len(set(lot_ids))
    assert "lot_loss" in lot_ids
    assert "lot_amzn_old" in lot_ids
    assert abs(plan.total_net_gain_loss_usd) <= Decimal("25.00")
    assert plan.est_total_tax_delta_usd == Decimal("0.00")
    assert abs(plan.net_cash_to_buffer_usd - Decimal("35000.00")) <= Decimal("25.00")

    # When target exceeds what loss+gain pairing can cover ($30k loss + $6.25k AMZN = $36.25k),
    # remaining cash falls back to LT high-basis VTI rather than dumping more low-basis AMZN.
    larger = plan_cash_buffer_withdrawal(
        profile=_sample_profile(),
        accounts=accounts,
        lots=lots,
        spending=spending,
        custom_raise_usd=Decimal("60000"),
        sale_date=date(2026, 6, 15),
        strategy=WithdrawalPlanStrategy.GAIN_NEUTRAL,
        gross_up_for_tax=False,
    )
    assert [t.lot_id for t in larger.trades] == ["lot_loss", "lot_amzn_old", "lot_lt_high"]
    # Net gain is only the ~10% gain on the ~$23.75k VTI fallback (~$2,375), not -$5k or +$48k
    assert Decimal("2000.00") <= larger.total_net_gain_loss_usd <= Decimal("2800.00")


def test_zero_loss_high_basis_skips_loss_lots_until_exhausted() -> None:
    accounts, lots = _sample_accounts_and_lots()
    spending = SpendingState(
        mode=SpendingMode.ESTIMATOR, monthly_essential_usd=Decimal("5000")
    )

    plan = plan_cash_buffer_withdrawal(
        profile=_sample_profile(),
        accounts=accounts,
        lots=lots,
        spending=spending,
        custom_raise_usd=Decimal("40000"),
        sale_date=date(2026, 6, 15),
        strategy=WithdrawalPlanStrategy.ZERO_LOSS_HIGH_BASIS,
        gross_up_for_tax=False,
    )
    assert [t.lot_id for t in plan.trades] == ["lot_lt_high"]
    assert all(t.realized_gain_loss_usd >= Decimal("0.00") for t in plan.trades)
    assert not any("Wash-sale reminder" in w for w in plan.warnings)

    # Raising more than all non-loss lots ($200k) finally falls back to the loss lot
    exhausted = plan_cash_buffer_withdrawal(
        profile=_sample_profile(),
        accounts=accounts,
        lots=lots,
        spending=spending,
        custom_raise_usd=Decimal("220000"),
        sale_date=date(2026, 6, 15),
        strategy=WithdrawalPlanStrategy.ZERO_LOSS_HIGH_BASIS,
        gross_up_for_tax=False,
    )
    assert exhausted.trades[-1].lot_id == "lot_loss"
    assert "fallback" in exhausted.trades[-1].reason.lower()


def test_tax_gain_harvest_fills_zero_fed_ltcg_and_aca_cap_then_high_basis() -> None:
    accounts, lots = _sample_accounts_and_lots()
    spending = SpendingState(
        mode=SpendingMode.ESTIMATOR, monthly_essential_usd=Decimal("5000")
    )
    # Profile has ACA enabled (size 2: FPL $21,150 * 3.90 = $82,485 ceiling).
    # With $42,485 YTD ordinary income, ACA headroom is $40,000 (< 0% Fed LTCG headroom of $88,615).
    plan = plan_cash_buffer_withdrawal(
        profile=_sample_profile(),
        accounts=accounts,
        lots=lots,
        spending=spending,
        custom_raise_usd=Decimal("70000"),
        sale_date=date(2026, 6, 15),
        strategy=WithdrawalPlanStrategy.TAX_GAIN_HARVEST,
        ytd_ordinary_income_usd=Decimal("42485"),
        gross_up_for_tax=False,
    )
    # Harvests AMZN (lowest-basis LT winner) while reserving headroom so Phase 2 high-basis VTI
    # finishes the remaining proceeds WITHOUT overshooting the $40,000 ACA / 0% LTCG room!
    assert [t.lot_id for t in plan.trades] == ["lot_amzn_old", "lot_lt_high"]
    assert abs(plan.total_gross_proceeds_usd - Decimal("70000.00")) <= Decimal("0.05")
    assert plan.total_net_gain_loss_usd <= Decimal("40000.00")
    assert plan.aca_headroom_remaining_usd is not None
    assert plan.aca_headroom_remaining_usd >= Decimal("0.00")
    assert plan.est_fed_tax_delta_usd == Decimal("0.00")
    assert plan.est_ca_tax_delta_usd > Decimal("0.00")
    assert any("California LTCG parity note" in w for w in plan.warnings)


def test_magi_caps_net_capital_loss_deduction_at_3000_and_warns_carryforward() -> None:
    accounts, _ = _sample_accounts_and_lots()
    big_loss_lot = UiTaxLot(
        id="lot_big_loss",
        account_id="brok_1",
        symbol="VXUS",
        lot_number="L-BIG-LOSS",
        acquired_date=date(2023, 2, 1),
        quantity=Decimal("1000"),
        cost_basis_usd=Decimal("100000.00"),
        current_price_usd=Decimal("78.00"),
        current_value_usd=Decimal("78000.00"),
    )
    spending = SpendingState(
        mode=SpendingMode.ESTIMATOR, monthly_essential_usd=Decimal("5000")
    )
    plan = plan_cash_buffer_withdrawal(
        profile=_sample_profile(),
        accounts=accounts,
        lots=[big_loss_lot],
        spending=spending,
        custom_raise_usd=Decimal("78000"),
        sale_date=date(2026, 6, 15),
        strategy=WithdrawalPlanStrategy.TAX_ACA_OPTIMIZED,
        ytd_ordinary_income_usd=Decimal("60000"),
        gross_up_for_tax=True,
    )
    assert plan.total_net_gain_loss_usd == Decimal("-22000.00")
    # IRC §1211(b): only $3,000 reduces MAGI this year ($60k - $3k = $57k), not $60k - $22k
    assert plan.aca_projected_magi_usd == Decimal("57000.00")
    assert any("$19,000.00 carries forward" in w for w in plan.warnings)


def test_multi_year_sell_taxable_lots_supports_new_strategies() -> None:
    from centsibility.config import LotSelectionStrategy
    from centsibility.domain.liquidity_gate import TaxableLotState, sell_taxable_lots

    lots = (
        TaxableLotState(
            lot_id="loss_1",
            symbol="VXUS",
            acquired_date=date(2023, 2, 1),
            cost_basis=Decimal("35000.00"),
            market_value=Decimal("30000.00"),
        ),
        TaxableLotState(
            lot_id="lt_hi",
            symbol="VTI",
            acquired_date=date(2022, 5, 1),
            cost_basis=Decimal("45000.00"),
            market_value=Decimal("50000.00"),
        ),
        TaxableLotState(
            lot_id="lt_win",
            symbol="AMZN",
            acquired_date=date(2019, 3, 1),
            cost_basis=Decimal("20000.00"),
            market_value=Decimal("100000.00"),
        ),
    )
    sale_dt = date(2026, 6, 15)

    # Gain-Neutral pairs loss_1 and lt_win for ~$0 net gain/loss
    gn = sell_taxable_lots(
        lots,
        proceeds_needed=Decimal("35000.00"),
        sale_date=sale_dt,
        strategy=LotSelectionStrategy.GAIN_NEUTRAL,
    )
    assert gn.gross_proceeds == Decimal("35000.00")
    assert abs(gn.short_term_gain_loss + gn.long_term_gain_loss) <= Decimal("0.05")

    # Zero-Loss High-Basis skips loss_1 completely
    zl = sell_taxable_lots(
        lots,
        proceeds_needed=Decimal("40000.00"),
        sale_date=sale_dt,
        strategy=LotSelectionStrategy.ZERO_LOSS_HIGH_BASIS,
    )
    assert zl.gross_proceeds == Decimal("40000.00")
    assert zl.long_term_gain_loss == Decimal("4000.00")
    assert any(
        lot.lot_id == "loss_1" and lot.market_value == Decimal("30000.00")
        for lot in zl.ending_lots
    )

    # Tax-Gain Harvest fills harvest cap from lt_win (80% gain), then finishes with lt_hi (10% gain)
    tgh = sell_taxable_lots(
        lots,
        proceeds_needed=Decimal("70000.00"),
        sale_date=sale_dt,
        strategy=LotSelectionStrategy.TAX_GAIN_HARVEST,
        gain_harvest_cap=Decimal("40000.00"),
    )
    assert tgh.gross_proceeds == Decimal("70000.00")
    # $50k from lt_win ($40k gain) + $20k from lt_hi ($2k gain) = $42k total LT gain
    assert tgh.long_term_gain_loss == Decimal("42000.00")
