"""Pure-Decimal Income Streams, FICA/SE Tax, and Pre-Retirement Contribution engine.

Models:
- W-2 Salary & Bonus (FICA: 6.2% SS up to wage base + 1.45% Medicare + 0.9% Additional Medicare)
- 1099 / Self-Employment (92.35% net earnings base, 12.4% SS + 2.9% Medicare + 50% SE deduction)
- Pensions & Annuities (ordinary income, no FICA, eligible for state retirement exemptions)
- One-time Windfalls / RSU Vests / Inheritances (ordinary, LTCG, or tax-free)
- Pre-tax 401(k), Roth, HSA, and employer match contributions during working years
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from centsibility.config import (
    FilingStatus,
    HouseholdMemberConfig,
    IncomeStreamConfig,
    IncomeStreamType,
    IncomeTaxTreatment,
)
from centsibility.money import ONE, ZERO, ensure_decimal, quantize_cents

# 2026 Federal FICA constants (pure Decimal)
SS_WAGE_BASE_2026 = Decimal("184500.00")
W2_SS_RATE = Decimal("0.062")
W2_MEDICARE_RATE = Decimal("0.0145")
SE_NET_EARNINGS_FACTOR = Decimal("0.9235")
SE_SS_RATE = Decimal("0.124")
SE_MEDICARE_RATE = Decimal("0.029")
ADDITIONAL_MEDICARE_RATE = Decimal("0.009")

ADDITIONAL_MEDICARE_THRESHOLDS: dict[FilingStatus, Decimal] = {
    FilingStatus.MFJ: Decimal("250000.00"),
    FilingStatus.SINGLE: Decimal("200000.00"),
    FilingStatus.HOH: Decimal("200000.00"),
    FilingStatus.MFS: Decimal("125000.00"),
}


@dataclass(frozen=True)
class IncomeYearSummary:
    """Aggregated income, FICA, and retirement-account contributions for a calendar year."""

    gross_earned_income_usd: Decimal = ZERO
    taxable_ordinary_income_usd: Decimal = ZERO
    pension_income_usd: Decimal = ZERO
    ltcg_income_usd: Decimal = ZERO
    tax_free_income_usd: Decimal = ZERO
    fica_tax_usd: Decimal = ZERO
    se_tax_deduction_usd: Decimal = ZERO
    pretax_401k_contribution_usd: Decimal = ZERO
    roth_contribution_usd: Decimal = ZERO
    hsa_contribution_usd: Decimal = ZERO
    employer_match_usd: Decimal = ZERO
    # Spendable cash before Federal/State income tax and FICA
    cash_inflow_before_tax_usd: Decimal = ZERO


def _is_stream_active(
    stream: IncomeStreamConfig,
    *,
    year: int,
    member_retirement_years: dict[str, int],
    default_retirement_year: int | None,
) -> bool:
    if not stream.enabled:
        return False
    if stream.stream_type is IncomeStreamType.ONE_TIME:
        return stream.start_year == year
    if stream.start_year is not None and year < stream.start_year:
        return False
    if stream.end_year is not None:
        return year <= stream.end_year
    if stream.end_at_retirement and stream.stream_type in (
        IncomeStreamType.W2_SALARY,
        IncomeStreamType.SELF_EMPLOYMENT,
    ):
        ret_yr = (
            member_retirement_years.get(stream.owner_id, default_retirement_year)
            if stream.owner_id
            else default_retirement_year
        )
        if ret_yr is not None and year >= ret_yr:
            return False
    return True


def project_income_streams_year(
    *,
    year: int,
    base_year: int,
    streams: list[IncomeStreamConfig],
    members: list[HouseholdMemberConfig],
    filing_status: FilingStatus,
    inflation_factor: Decimal = ONE,
) -> IncomeYearSummary:
    """Project all configured income streams for `year` with exact-Decimal FICA and deferrals."""
    if not streams:
        return IncomeYearSummary()

    inf = max(ONE, ensure_decimal(inflation_factor))
    member_ret_years = {m.id: m.retirement_date.year for m in members}
    default_ret_year = members[0].retirement_date.year if members else None
    ss_wage_base = quantize_cents(SS_WAGE_BASE_2026 * inf)

    gross_earned = ZERO
    taxable_ord = ZERO
    pension_inc = ZERO
    ltcg_inc = ZERO
    tax_free_inc = ZERO
    pretax_401k = ZERO
    roth_contrib = ZERO
    hsa_contrib = ZERO
    emp_match = ZERO

    # Track per-owner wages for Social Security wage base cap
    w2_by_owner: dict[str, Decimal] = {}
    se_by_owner: dict[str, Decimal] = {}

    for stream in streams:
        if not _is_stream_active(
            stream,
            year=year,
            member_retirement_years=member_ret_years,
            default_retirement_year=default_ret_year,
        ):
            continue

        elapsed = max(0, year - (stream.start_year if stream.start_year is not None else base_year))
        if stream.stream_type is IncomeStreamType.ONE_TIME:
            growth_mult = ONE
        elif stream.inflate_with_cpi:
            growth_mult = inf
        else:
            growth_mult = (ONE + stream.annual_growth_rate) ** elapsed

        amount = quantize_cents(stream.annual_amount_usd * growth_mult)
        owner_key = stream.owner_id or "__household__"

        # Contributions scale with inflation if non-zero
        s_pretax = quantize_cents(min(amount, stream.pretax_401k_contribution_usd * inf))
        s_roth = quantize_cents(
            min(max(ZERO, amount - s_pretax), stream.roth_contribution_usd * inf)
        )
        s_hsa = quantize_cents(
            min(max(ZERO, amount - s_pretax - s_roth), stream.hsa_contribution_usd * inf)
        )
        s_match = quantize_cents(stream.employer_match_usd * inf)

        pretax_401k = quantize_cents(pretax_401k + s_pretax)
        roth_contrib = quantize_cents(roth_contrib + s_roth)
        hsa_contrib = quantize_cents(hsa_contrib + s_hsa)
        emp_match = quantize_cents(emp_match + s_match)

        if stream.stream_type is IncomeStreamType.W2_SALARY:
            gross_earned = quantize_cents(gross_earned + amount)
            # Pre-tax 401k and HSA reduce Federal taxable wages (Section 125 HSA also FICA-exempt)
            taxable_wages = max(ZERO, quantize_cents(amount - s_pretax - s_hsa))
            taxable_ord = quantize_cents(taxable_ord + taxable_wages)
            fica_wages = max(ZERO, quantize_cents(amount - s_hsa))
            w2_by_owner[owner_key] = quantize_cents(w2_by_owner.get(owner_key, ZERO) + fica_wages)
        elif stream.stream_type is IncomeStreamType.SELF_EMPLOYMENT:
            gross_earned = quantize_cents(gross_earned + amount)
            taxable_se = max(ZERO, quantize_cents(amount - s_pretax - s_hsa))
            taxable_ord = quantize_cents(taxable_ord + taxable_se)
            se_by_owner[owner_key] = quantize_cents(se_by_owner.get(owner_key, ZERO) + amount)
        elif stream.stream_type is IncomeStreamType.PENSION:
            if stream.tax_treatment is IncomeTaxTreatment.TAX_FREE:
                tax_free_inc = quantize_cents(tax_free_inc + amount)
            else:
                pension_inc = quantize_cents(pension_inc + amount)
        else:
            # Annuity, one-time windfall, or other passive income
            if stream.tax_treatment is IncomeTaxTreatment.TAX_FREE:
                tax_free_inc = quantize_cents(tax_free_inc + amount)
            elif stream.tax_treatment is IncomeTaxTreatment.LTCG:
                ltcg_inc = quantize_cents(ltcg_inc + amount)
            else:
                taxable_ord = quantize_cents(taxable_ord + amount)

    # Compute per-owner Social Security & Medicare FICA + SE tax
    total_fica = ZERO
    total_se_tax = ZERO
    combined_medicare_wages = ZERO
    all_owners = set(w2_by_owner) | set(se_by_owner)
    for owner_key in all_owners:
        w2_wages = w2_by_owner.get(owner_key, ZERO)
        se_gross = se_by_owner.get(owner_key, ZERO)
        se_base = quantize_cents(se_gross * SE_NET_EARNINGS_FACTOR)

        # W-2 FICA
        w2_ss_wages = min(w2_wages, ss_wage_base)
        w2_ss_tax = quantize_cents(w2_ss_wages * W2_SS_RATE)
        w2_med_tax = quantize_cents(w2_wages * W2_MEDICARE_RATE)

        # SE tax (Social Security cap shared with W-2 wages for the same person)
        remaining_ss_room = max(ZERO, quantize_cents(ss_wage_base - w2_ss_wages))
        se_ss_tax = quantize_cents(min(se_base, remaining_ss_room) * SE_SS_RATE)
        se_med_tax = quantize_cents(se_base * SE_MEDICARE_RATE)
        owner_se_tax = quantize_cents(se_ss_tax + se_med_tax)

        total_se_tax = quantize_cents(total_se_tax + owner_se_tax)
        total_fica = quantize_cents(total_fica + w2_ss_tax + w2_med_tax + owner_se_tax)
        combined_medicare_wages = quantize_cents(combined_medicare_wages + w2_wages + se_base)

    # Additional Medicare Tax (0.9% on combined household wages/SE above unindexed threshold)
    add_med_thresh = ADDITIONAL_MEDICARE_THRESHOLDS.get(filing_status, Decimal("200000.00"))
    if combined_medicare_wages > add_med_thresh:
        add_med_tax = quantize_cents(
            (combined_medicare_wages - add_med_thresh) * ADDITIONAL_MEDICARE_RATE
        )
        total_fica = quantize_cents(total_fica + add_med_tax)

    # 50% of Self-Employment tax is an above-the-line Federal deduction
    se_deduction = quantize_cents(total_se_tax * Decimal("0.5"))
    taxable_ord = max(ZERO, quantize_cents(taxable_ord - se_deduction))

    # Spendable cash inflow before income tax and FICA = gross inflows minus employee deferrals
    gross_all = quantize_cents(gross_earned + pension_inc + ltcg_inc + tax_free_inc)
    # Include non-earned ordinary streams that went straight into taxable_ord
    employee_deferrals = quantize_cents(pretax_401k + roth_contrib + hsa_contrib)
    non_earned_ord = max(
        ZERO, quantize_cents(taxable_ord + se_deduction + pretax_401k + hsa_contrib - gross_earned)
    )
    cash_before_tax = max(ZERO, quantize_cents(gross_all + non_earned_ord - employee_deferrals))

    return IncomeYearSummary(
        gross_earned_income_usd=gross_earned,
        taxable_ordinary_income_usd=taxable_ord,
        pension_income_usd=pension_inc,
        ltcg_income_usd=ltcg_inc,
        tax_free_income_usd=tax_free_inc,
        fica_tax_usd=total_fica,
        se_tax_deduction_usd=se_deduction,
        pretax_401k_contribution_usd=pretax_401k,
        roth_contribution_usd=roth_contrib,
        hsa_contribution_usd=hsa_contrib,
        employer_match_usd=emp_match,
        cash_inflow_before_tax_usd=cash_before_tax,
    )
