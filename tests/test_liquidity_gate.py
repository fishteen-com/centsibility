"""Unit tests for pre-59.5 liquidity gate, Roth 5-yr ladder cohorts, Rule of 55, SEPP, and lots."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from centsibility.config import LotSelectionStrategy, SeppMethod, TaxBucket
from centsibility.domain.liquidity_gate import (
    RothAccountState,
    RothConversionCohort,
    TaxableLotState,
    compute_sepp_annual_amount,
    is_rule_of_55_exempt,
    is_sepp_obligation_active,
    record_roth_conversion,
    sell_taxable_lots,
    withdraw_from_roth,
)


def test_roth_five_year_ladder_seasoning_and_irs_ordering() -> None:
    # Start with $20k original contributions, $15k 2024 conversion (taxable), $10k 2026 conversion,
    # plus $25k earnings => total $70k
    state = RothAccountState(
        total_balance=Decimal("70000.00"),
        original_contributions=Decimal("20000.00"),
        cohorts=(
            RothConversionCohort(tax_year=2024, taxable_remaining=Decimal("15000.00")),
            RothConversionCohort(
                tax_year=2026,
                taxable_remaining=Decimal("8000.00"),
                nontaxable_remaining=Decimal("2000.00"),
            ),
        ),
    )
    assert state.earnings_balance == Decimal("25000.00")

    # In 2028 (age 52): 2024 cohort is NOT seasoned yet (2024 + 5 = 2029)
    assert state.penalty_free_available(2028, Decimal("52")) == Decimal("20000.00")
    # On Jan 1, 2029 (age 53): 2024 cohort ($15k) unlocks! Total penalty-free = $35,000
    assert state.penalty_free_available(2029, Decimal("53")) == Decimal("35000.00")

    # Withdraw $30k penalty-free in 2029: draws $20k contributions + $10k of seasoned 2024 cohort
    res = withdraw_from_roth(
        state,
        amount=Decimal("30000.00"),
        current_year=2029,
        owner_age=Decimal("53"),
        allow_penalized=False,
    )
    assert res.from_contributions == Decimal("20000.00")
    assert res.from_seasoned_conversions == Decimal("10000.00")
    assert res.penalty_base_amount == Decimal("0.00")
    assert res.taxable_ordinary_income == Decimal("0.00")
    assert res.ending_state.total_balance == Decimal("40000.00")

    # Now tap $12k more in 2029 with allow_penalized=True:
    # Remaining seasoned 2024 = $5k ($0 penalty), then unseasoned 2026 taxable = $7k (penalized!)
    pen_res = withdraw_from_roth(
        res.ending_state,
        amount=Decimal("12000.00"),
        current_year=2029,
        owner_age=Decimal("53"),
        allow_penalized=True,
    )
    assert pen_res.from_seasoned_conversions == Decimal("5000.00")
    assert pen_res.from_unseasoned_taxable_conversions == Decimal("7000.00")
    assert pen_res.penalty_base_amount == Decimal("7000.00")
    assert pen_res.taxable_ordinary_income == Decimal("0.00")  # Already taxed on conversion!

    # Record a new 2029 conversion cohort and confirm it merges/sorts properly
    after_conv = record_roth_conversion(
        pen_res.ending_state, tax_year=2029, taxable_converted=Decimal("25000.00")
    )
    assert after_conv.cohorts[-1].tax_year == 2029
    assert after_conv.cohorts[-1].is_seasoned(2033) is False
    assert after_conv.cohorts[-1].is_seasoned(2034) is True


def test_rule_of_55_and_72t_sepp_exemptions() -> None:
    assert (
        is_rule_of_55_exempt(
            tax_bucket=TaxBucket.TRADITIONAL_401K,
            account_rule_of_55_eligible=True,
            strategy_enable_rule_of_55=True,
            separation_age=Decimal("55"),
            current_age=Decimal("56"),
        )
        is True
    )
    # Separating at age 54 does NOT qualify for Rule of 55
    assert (
        is_rule_of_55_exempt(
            tax_bucket=TaxBucket.TRADITIONAL_401K,
            account_rule_of_55_eligible=True,
            strategy_enable_rule_of_55=True,
            separation_age=Decimal("54"),
            current_age=Decimal("56"),
        )
        is False
    )
    # Traditional IRA is never Rule-of-55 eligible
    assert (
        is_rule_of_55_exempt(
            tax_bucket=TaxBucket.TRADITIONAL_IRA,
            account_rule_of_55_eligible=True,
            strategy_enable_rule_of_55=True,
            separation_age=Decimal("55"),
            current_age=Decimal("56"),
        )
        is False
    )

    # 72(t) SEPP amounts and lock-in duration (later of 5 years or age 59.5)
    sepp_rmd = compute_sepp_annual_amount(
        account_balance=Decimal("500000.00"), owner_age=52, method=SeppMethod.RMD
    )
    sepp_amort = compute_sepp_annual_amount(
        account_balance=Decimal("500000.00"), owner_age=52, method=SeppMethod.FIXED_AMORTIZATION
    )
    assert sepp_amort > sepp_rmd > Decimal("10000.00")
    # Started at age 56 in 2038: at age 60 in 2042 (only 4 years elapsed) -> STILL active!
    assert is_sepp_obligation_active(
        sepp_start_year=2038, current_year=2042, owner_age=Decimal("60")
    )
    # In 2043 (5 years elapsed AND >= 59.5) -> obligation ends
    assert not is_sepp_obligation_active(
        sepp_start_year=2038, current_year=2043, owner_age=Decimal("61")
    )


def test_taxable_lot_selection_high_basis_first_and_gain_cap() -> None:
    lots = (
        # Low-basis long-term lot (50% gain)
        TaxableLotState("low_basis", "VTI", date(2019, 3, 15), Decimal("50000"), Decimal("100000")),
        # High-basis long-term lot (10% gain)
        TaxableLotState("high_basis", "VTI", date(2024, 2, 29), Decimal("45000"), Decimal("50000")),
        # Loss lot (-10% loss)
        TaxableLotState("loss_lot", "VXUS", date(2025, 6, 10), Decimal("22000"), Decimal("20000")),
    )

    # Raising $60k with HIGH_BASIS_FIRST sells loss_lot ($20k, -$2k) + $40k of high_basis (+$4k)
    sale = sell_taxable_lots(
        lots,
        proceeds_needed=Decimal("60000.00"),
        sale_date=date(2026, 7, 1),
        strategy=LotSelectionStrategy.HIGH_BASIS_FIRST,
    )
    assert sale.gross_proceeds == Decimal("60000.00")
    assert sale.long_term_gain_loss == Decimal("2000.00")  # -2,000 + 4,000
    assert sale.cost_basis_recovered == Decimal("58000.00")

    # With strict max_net_gain_allowed = $3,000, trying to raise $100k stops once net gain hits $3k
    capped = sell_taxable_lots(
        lots,
        proceeds_needed=Decimal("100000.00"),
        sale_date=date(2026, 7, 1),
        strategy=LotSelectionStrategy.HIGH_BASIS_FIRST,
        max_net_gain_allowed=Decimal("3000.00"),
    )
    assert capped.short_term_gain_loss + capped.long_term_gain_loss <= Decimal("3000.00")
    assert capped.gross_proceeds == Decimal("70000.00")  # $20k (-2k) + $50k (+5k) = +3k net gain


def test_sepp_single_life_table_monotonically_decreases_across_ages_64_to_75() -> None:
    """IRS Pub 590-B Table I must not jump up to Table III (27.4) for ages 65-71."""
    from centsibility.domain.liquidity_gate import _single_life_expectancy_approx

    assert _single_life_expectancy_approx(64) == Decimal("23.7")
    assert _single_life_expectancy_approx(65) == Decimal("22.9")
    assert _single_life_expectancy_approx(71) == Decimal("18.0")
    assert _single_life_expectancy_approx(72) == Decimal("17.2")
    prev = _single_life_expectancy_approx(40)
    for age in range(41, 81):
        cur = _single_life_expectancy_approx(age)
        assert cur < prev, f"Age {age} ({cur}) should be < age {age - 1} ({prev})"
        prev = cur
