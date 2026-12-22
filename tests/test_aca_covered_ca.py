"""Edge-case unit tests for Covered California / ACA Pre-65 subsidy & 400% FPL cliff engine."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from centsibility.config import AcaCoveredCaConfig, load_config
from centsibility.domain.aca_covered_ca import (
    CsrTier,
    compute_aca_subsidy,
    compute_benchmark_slcsp_annual,
    compute_fpl_usd,
)


def _example_aca_cfg(*, enhanced_8_5: bool = False) -> AcaCoveredCaConfig:
    cfg = load_config(Path(__file__).resolve().parent.parent / "config.example.yaml").aca_covered_ca
    return cfg.model_copy(update={"enhanced_8_5_cap_enabled": enhanced_8_5})


def test_cms_age_rating_and_medicare_age_65_cutoff() -> None:
    # Age 40 reference = $540/mo -> $6,480/yr for one 40-year-old
    slcsp_40 = compute_benchmark_slcsp_annual([40], Decimal("540.00"))
    assert slcsp_40 == Decimal("6480.00")

    # Age 64 factor = 3.000 vs Age 40 factor = 1.278 -> much higher benchmark
    slcsp_64 = compute_benchmark_slcsp_annual([64], Decimal("540.00"))
    assert slcsp_64 > slcsp_40 * Decimal("2.3")

    # Age 65 transitions to Medicare -> $0 ACA SLCSP
    assert compute_benchmark_slcsp_annual([65, 67], Decimal("540.00")) == Decimal("0.00")

    # Mixed couple (65 + 62): only the 62-year-old is covered on ACA
    mixed = compute_benchmark_slcsp_annual([65, 62], Decimal("540.00"))
    single_62 = compute_benchmark_slcsp_annual([62], Decimal("540.00"))
    assert mixed == single_62


def test_400_fpl_subsidy_cliff_exact_dollar_jump() -> None:
    cfg = _example_aca_cfg(enhanced_8_5=False)
    fpl_2 = compute_fpl_usd(household_size=2)
    assert fpl_2 == Decimal("21150.00")  # 15,650 + 5,500
    cliff_exact = fpl_2 * Decimal("4.00")  # $84,600.00

    # At exactly 400% FPL ($84,600): still eligible for full PTC!
    below_or_at = compute_aca_subsidy(
        aca_magi=cliff_exact,
        household_size=2,
        member_ages=[55, 53],
        config=cfg,
    )
    assert below_or_at.hit_400_fpl_cliff is False
    assert below_or_at.premium_tax_credit_annual_usd > Decimal("10000.00")
    assert below_or_at.net_premium_annual_usd < below_or_at.benchmark_slcsp_annual_usd
    assert below_or_at.magi_headroom_to_400_cliff_usd == Decimal("0.00")

    # $1 over 400% FPL ($84,601): cliff triggers -> PTC drops immediately to $0!
    over_by_one = compute_aca_subsidy(
        aca_magi=cliff_exact + Decimal("1.00"),
        household_size=2,
        member_ages=[55, 53],
        config=cfg,
    )
    assert over_by_one.hit_400_fpl_cliff is True
    assert over_by_one.premium_tax_credit_annual_usd == Decimal("0.00")
    assert over_by_one.net_premium_annual_usd == over_by_one.benchmark_slcsp_annual_usd
    # Net premium jumps by the entire lost subsidy for just $1 of extra MAGI
    assert (
        over_by_one.net_premium_annual_usd - below_or_at.net_premium_annual_usd
        == below_or_at.premium_tax_credit_annual_usd
    )


def test_enhanced_8_5_cap_toggle_eliminates_cliff() -> None:
    cfg_enhanced = _example_aca_cfg(enhanced_8_5=True)
    fpl_2 = compute_fpl_usd(household_size=2)
    magi_450 = fpl_2 * Decimal("4.50")  # $95,175.00

    res = compute_aca_subsidy(
        aca_magi=magi_450,
        household_size=2,
        member_ages=[58, 56],
        config=cfg_enhanced,
    )
    assert res.hit_400_fpl_cliff is False
    assert res.applicable_percentage == Decimal("0.0850")
    assert res.expected_contribution_annual_usd == Decimal("8089.88")  # 95,175 * 8.5%
    assert res.net_premium_annual_usd == Decimal("8089.88")
    assert res.premium_tax_credit_annual_usd > Decimal("15000.00")


def test_csr_tier_boundaries_and_magi_headroom() -> None:
    cfg = _example_aca_cfg(enhanced_8_5=False)
    fpl_2 = compute_fpl_usd(household_size=2)

    r_140 = compute_aca_subsidy(
        aca_magi=fpl_2 * Decimal("1.40"), household_size=2, member_ages=[52, 50], config=cfg
    )
    assert r_140.csr_tier is CsrTier.CSR_94
    assert r_140.medi_cal_eligible is False  # > 138%

    r_135 = compute_aca_subsidy(
        aca_magi=fpl_2 * Decimal("1.35"), household_size=2, member_ages=[52, 50], config=cfg
    )
    assert r_135.medi_cal_eligible is True

    r_200 = compute_aca_subsidy(
        aca_magi=fpl_2 * Decimal("2.00"), household_size=2, member_ages=[52, 50], config=cfg
    )
    assert r_200.csr_tier is CsrTier.CSR_87

    r_250 = compute_aca_subsidy(
        aca_magi=fpl_2 * Decimal("2.50"), household_size=2, member_ages=[52, 50], config=cfg
    )
    assert r_250.csr_tier is CsrTier.CSR_73

    r_300 = compute_aca_subsidy(
        aca_magi=fpl_2 * Decimal("3.00"), household_size=2, member_ages=[52, 50], config=cfg
    )
    assert r_300.csr_tier is CsrTier.SILVER_STANDARD
    # Target ceiling = 3.90 * 21,150 = 82,485; current MAGI = 63,450 -> headroom = 19,035
    assert r_300.magi_headroom_to_target_usd == Decimal("19035.00")
    assert r_300.magi_headroom_to_400_cliff_usd == Decimal("21150.00")


def test_all_members_65_plus_returns_medicare_only() -> None:
    cfg = _example_aca_cfg()
    res = compute_aca_subsidy(
        aca_magi=Decimal("90000.00"),
        household_size=2,
        member_ages=[65, 66],
        config=cfg,
    )
    assert res.pre_65_covered_count == 0
    assert res.csr_tier is CsrTier.MEDICARE_ONLY
    assert res.net_premium_annual_usd == Decimal("0.00")
    assert res.total_estimated_aca_cost_usd == Decimal("0.00")
