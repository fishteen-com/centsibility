"""Pure-Decimal Covered California / ACA Pre-65 subsidy, cliff, and CSR calculator.

Covers:
- CMS 3:1 age-rated Silver benchmark (SLCSP) for all household members under age 65
- Post-2025 statutory 400% FPL subsidy cliff (default: enhanced_8_5_cap_enabled=False)
- Sensitivity toggle for IRA enhanced 8.5% income cap (enhanced_8_5_cap_enabled=True)
- Cost-Sharing Reduction (CSR) tiers: 94% (<=150% FPL), 87% (<=200%), 73% (<=250%), Standard
- Exact MAGI headroom calculations to target FPL ceiling and 400% cliff
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

import yaml

from centsibility.config import AcaCoveredCaConfig
from centsibility.domain.state_taxes import get_state_profile
from centsibility.money import ONE, ZERO, ensure_decimal, quantize_cents

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
TWELVE = Decimal("12")


class CsrTier(enum.StrEnum):
    CSR_94 = "csr_94"
    CSR_87 = "csr_87"
    CSR_73 = "csr_73"
    SILVER_STANDARD = "silver_standard"
    MEDICARE_ONLY = "medicare_only"


@dataclass(frozen=True)
class FplBand:
    min_fpl: Decimal
    max_fpl: Decimal | None
    start_pct: Decimal
    end_pct: Decimal


@dataclass(frozen=True)
class AcaTables:
    base_1_person: Decimal
    per_additional_person: Decimal
    medi_cal_fpl_threshold: Decimal
    subsidy_cliff_fpl: Decimal
    statutory_bands: tuple[FplBand, ...]
    enhanced_bands: tuple[FplBand, ...]


@dataclass(frozen=True)
class CmsAgeCurve:
    reference_age: int
    factors: dict[int, Decimal]

    def factor_for_age(self, age: int) -> Decimal:
        capped = min(max(age, 0), 64)
        return self.factors[capped]


def _parse_bands(raw_bands: list[dict[str, str | None]]) -> tuple[FplBand, ...]:
    out: list[FplBand] = []
    for item in raw_bands:
        min_raw = item["min_fpl"]
        start_raw = item["start_pct"]
        end_raw = item["end_pct"]
        assert min_raw is not None and start_raw is not None and end_raw is not None
        max_raw = item["max_fpl"]
        out.append(
            FplBand(
                min_fpl=ensure_decimal(min_raw),
                max_fpl=None if max_raw is None else ensure_decimal(max_raw),
                start_pct=ensure_decimal(start_raw),
                end_pct=ensure_decimal(end_raw),
            )
        )
    return tuple(out)


@lru_cache(maxsize=2)
def load_aca_tables(path: Path | None = None) -> AcaTables:
    table_path = path or (DATA_DIR / "tax_tables_2026.yaml")
    raw = yaml.safe_load(table_path.read_text(encoding="utf-8"))["aca_fpl"]
    return AcaTables(
        base_1_person=ensure_decimal(raw["base_1_person"]),
        per_additional_person=ensure_decimal(raw["per_additional_person"]),
        medi_cal_fpl_threshold=ensure_decimal(raw["medi_cal_fpl_threshold"]),
        subsidy_cliff_fpl=ensure_decimal(raw["subsidy_cliff_fpl"]),
        statutory_bands=_parse_bands(raw["statutory_bands"]),
        enhanced_bands=_parse_bands(raw["enhanced_bands"]),
    )


@lru_cache(maxsize=2)
def load_cms_age_curve(path: Path | None = None) -> CmsAgeCurve:
    curve_path = path or (DATA_DIR / "cms_age_curve.yaml")
    raw = yaml.safe_load(curve_path.read_text(encoding="utf-8"))
    return CmsAgeCurve(
        reference_age=int(raw["reference_age"]),
        factors={int(age): ensure_decimal(val) for age, val in raw["factors"].items()},
    )


def compute_fpl_usd(
    household_size: int,
    inflation_factor: Decimal = ONE,
    tables: AcaTables | None = None,
) -> Decimal:
    """Compute HHS Federal Poverty Level for a household size in the 48 contiguous states."""
    if household_size < 1:
        raise ValueError(f"household_size must be >= 1, got {household_size}")
    tbl = tables or load_aca_tables()
    inf = ensure_decimal(inflation_factor, field_name="inflation_factor")
    base = tbl.base_1_person + Decimal(household_size - 1) * tbl.per_additional_person
    return quantize_cents(base * inf)


def compute_benchmark_slcsp_annual(
    member_ages: list[int] | tuple[int, ...],
    benchmark_silver_monthly_age40_usd: Decimal,
    medical_inflation_factor: Decimal = ONE,
    age_curve: CmsAgeCurve | None = None,
    member_aca_months: list[int] | tuple[int, ...] | None = None,
) -> Decimal:
    """Compute annual age-rated Silver benchmark (SLCSP) for all pre-65 household members.

    When `member_aca_months` is provided (e.g. for a member turning 65 mid-year), each member's
    age-rated monthly benchmark is multiplied by their pre-Medicare months (0..12).
    """
    curve = age_curve or load_cms_age_curve()
    age40_monthly = ensure_decimal(
        benchmark_silver_monthly_age40_usd, field_name="benchmark_silver_monthly_age40_usd"
    )
    med_inf = ensure_decimal(medical_inflation_factor, field_name="medical_inflation_factor")
    ref_factor = curve.factor_for_age(curve.reference_age)

    annual_total = ZERO
    for idx, age in enumerate(member_ages):
        if member_aca_months is not None and idx < len(member_aca_months):
            months = min(12, max(0, member_aca_months[idx]))
            if months <= 0:
                continue
            rate_age = min(age, 64)
        else:
            if age >= 65:
                continue  # Medicare eligible
            months = 12
            rate_age = age
        member_factor = curve.factor_for_age(rate_age)
        annual_total += age40_monthly * (member_factor / ref_factor) * med_inf * Decimal(months)

    return quantize_cents(annual_total)


def _interpolate_applicable_pct(
    fpl_ratio: Decimal, bands: tuple[FplBand, ...]
) -> Decimal | None:
    """Piecewise-linear interpolation of ACA applicable percentage across FPL bands."""
    for band in bands:
        if band.max_fpl is None:
            if fpl_ratio >= band.min_fpl:
                return band.start_pct
            continue
        if fpl_ratio <= band.max_fpl:
            span = band.max_fpl - band.min_fpl
            if span <= ZERO or fpl_ratio <= band.min_fpl:
                return band.start_pct
            progress = (fpl_ratio - band.min_fpl) / span
            return band.start_pct + progress * (band.end_pct - band.start_pct)
    return None


@dataclass(frozen=True)
class AcaResult:
    pre_65_covered_count: int
    fpl_usd: Decimal
    fpl_ratio: Decimal
    benchmark_slcsp_annual_usd: Decimal
    applicable_percentage: Decimal | None
    expected_contribution_annual_usd: Decimal
    premium_tax_credit_annual_usd: Decimal
    net_premium_annual_usd: Decimal
    hit_400_fpl_cliff: bool
    medi_cal_eligible: bool
    csr_tier: CsrTier
    estimated_oop_annual_usd: Decimal
    total_estimated_aca_cost_usd: Decimal
    magi_headroom_to_target_usd: Decimal
    magi_headroom_to_400_cliff_usd: Decimal

    @property
    def medicaid_eligible(self) -> bool:
        """Generic state-neutral alias for `medi_cal_eligible`."""
        return self.medi_cal_eligible

    @classmethod
    def inactive(cls, *, fpl_usd: Decimal = ZERO, fpl_ratio: Decimal = ZERO) -> AcaResult:
        """Return a zeroed Medicare-only / employer-covered ACA result."""
        return cls(
            pre_65_covered_count=0,
            fpl_usd=fpl_usd,
            fpl_ratio=fpl_ratio,
            benchmark_slcsp_annual_usd=ZERO,
            applicable_percentage=None,
            expected_contribution_annual_usd=ZERO,
            premium_tax_credit_annual_usd=ZERO,
            net_premium_annual_usd=ZERO,
            hit_400_fpl_cliff=False,
            medi_cal_eligible=False,
            csr_tier=CsrTier.MEDICARE_ONLY,
            estimated_oop_annual_usd=ZERO,
            total_estimated_aca_cost_usd=ZERO,
            magi_headroom_to_target_usd=ZERO,
            magi_headroom_to_400_cliff_usd=ZERO,
        )


def compute_aca_subsidy(
    *,
    aca_magi: Decimal,
    household_size: int,
    member_ages: list[int] | tuple[int, ...],
    config: AcaCoveredCaConfig,
    inflation_factor: Decimal = ONE,
    medical_inflation_factor: Decimal = ONE,
    tables: AcaTables | None = None,
    age_curve: CmsAgeCurve | None = None,
    member_aca_months: list[int] | tuple[int, ...] | None = None,
    state_code: str = "CA",
) -> AcaResult:
    """Calculate ACA Marketplace benchmark premium, PTC, 400% FPL cliff, Medicaid, & CSR tier."""
    tbl = tables or load_aca_tables()
    magi = max(ZERO, ensure_decimal(aca_magi, field_name="aca_magi"))
    inf = ensure_decimal(inflation_factor, field_name="inflation_factor")
    med_inf = ensure_decimal(medical_inflation_factor, field_name="medical_inflation_factor")

    fpl_usd = compute_fpl_usd(household_size, inflation_factor=inf, tables=tbl)
    fpl_ratio = magi / fpl_usd if fpl_usd > ZERO else ZERO
    cliff_magi = quantize_cents(fpl_usd * tbl.subsidy_cliff_fpl)
    target_magi = quantize_cents(fpl_usd * config.target_fpl_ceiling_pct)

    if member_aca_months is not None:
        covered_pairs = [
            (age, min(12, max(0, m)))
            for age, m in zip(member_ages, member_aca_months, strict=False)
            if m > 0
        ]
        covered_count = sum(1 for age in member_ages if age < 65)
        has_any_months = bool(covered_pairs)
        max_months = max((m for _, m in covered_pairs), default=0)
    else:
        pre_65_ages = [age for age in member_ages if age < 65]
        covered_count = len(pre_65_ages)
        has_any_months = covered_count > 0
        max_months = 12 if covered_count > 0 else 0

    if not config.enabled or not has_any_months:
        return AcaResult.inactive(fpl_usd=fpl_usd, fpl_ratio=fpl_ratio)

    slcsp = compute_benchmark_slcsp_annual(
        member_ages,
        config.benchmark_silver_monthly_age40_usd,
        medical_inflation_factor=med_inf,
        age_curve=age_curve,
        member_aca_months=member_aca_months,
    )

    is_expansion = (
        config.medicaid_expansion
        if config.medicaid_expansion is not None
        else get_state_profile(state_code).medicaid_expansion
    )
    medi_cal = is_expansion and (fpl_ratio <= tbl.medi_cal_fpl_threshold)
    in_coverage_gap = (not is_expansion) and (fpl_ratio < ONE)
    bands = tbl.enhanced_bands if config.enhanced_8_5_cap_enabled else tbl.statutory_bands
    applicable_pct = (
        None if (medi_cal or in_coverage_gap) else _interpolate_applicable_pct(fpl_ratio, bands)
    )

    hit_cliff = (not config.enhanced_8_5_cap_enabled) and (fpl_ratio > tbl.subsidy_cliff_fpl)
    if medi_cal:
        # In Medicaid expansion states, <=138% FPL routes to Medicaid ($0 premium/PTC)
        expected_contrib = ZERO
        ptc = ZERO
        net_premium = ZERO
    elif in_coverage_gap or hit_cliff or applicable_pct is None:
        expected_contrib = slcsp
        ptc = ZERO
        net_premium = slcsp
    else:
        # Prorate annual expected contribution by max months any household member is on ACA
        prorate = Decimal(max_months) / TWELVE
        expected_contrib = quantize_cents(magi * applicable_pct * prorate)
        ptc = quantize_cents(max(ZERO, slcsp - expected_contrib))
        net_premium = quantize_cents(slcsp - ptc)

    if config.csr_enabled:
        if fpl_ratio <= Decimal("1.50"):
            csr_tier = CsrTier.CSR_94
            oop_base = ZERO if medi_cal else config.estimated_oop_by_csr_tier_usd.csr_94
        elif fpl_ratio <= Decimal("2.00"):
            csr_tier = CsrTier.CSR_87
            oop_base = config.estimated_oop_by_csr_tier_usd.csr_87
        elif fpl_ratio <= Decimal("2.50"):
            csr_tier = CsrTier.CSR_73
            oop_base = config.estimated_oop_by_csr_tier_usd.csr_73
        else:
            csr_tier = CsrTier.SILVER_STANDARD
            oop_base = config.estimated_oop_by_csr_tier_usd.silver_standard
    else:
        csr_tier = CsrTier.SILVER_STANDARD
        oop_base = ZERO if medi_cal else config.estimated_oop_by_csr_tier_usd.silver_standard

    oop_annual = quantize_cents(oop_base * med_inf * (Decimal(max_months) / TWELVE))

    return AcaResult(
        pre_65_covered_count=covered_count,
        fpl_usd=fpl_usd,
        fpl_ratio=fpl_ratio,
        benchmark_slcsp_annual_usd=slcsp,
        applicable_percentage=applicable_pct,
        expected_contribution_annual_usd=expected_contrib,
        premium_tax_credit_annual_usd=ptc,
        net_premium_annual_usd=net_premium,
        hit_400_fpl_cliff=hit_cliff,
        medi_cal_eligible=medi_cal,
        csr_tier=csr_tier,
        estimated_oop_annual_usd=oop_annual,
        total_estimated_aca_cost_usd=quantize_cents(net_premium + oop_annual),
        magi_headroom_to_target_usd=quantize_cents(max(ZERO, target_magi - magi)),
        magi_headroom_to_400_cliff_usd=quantize_cents(max(ZERO, cliff_magi - magi)),
    )
