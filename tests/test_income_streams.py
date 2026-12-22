"""Tests for generic income streams, FICA/SE tax, contributions, and deterministic integration."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from centsibility.config import (
    FilingStatus,
    HouseholdMemberConfig,
    IncomeStreamConfig,
    IncomeStreamType,
    IncomeTaxTreatment,
    SocialSecurityConfig,
)
from centsibility.domain.income import project_income_streams_year
from centsibility.money import ONE, ZERO


def _members() -> list[HouseholdMemberConfig]:
    return [
        HouseholdMemberConfig(
            id="primary",
            birth_date=date(1982, 5, 15),
            retirement_date=date(2030, 1, 1),
            social_security=SocialSecurityConfig(
                claiming_age=70, pia_monthly_usd=Decimal("3200.00")
            ),
        ),
        HouseholdMemberConfig(
            id="spouse",
            birth_date=date(1984, 9, 20),
            retirement_date=date(2032, 1, 1),
            social_security=SocialSecurityConfig(
                claiming_age=67, pia_monthly_usd=Decimal("2400.00")
            ),
        ),
    ]


def test_w2_salary_fica_deferrals_and_retirement_cutoff() -> None:
    stream = IncomeStreamConfig(
        id="w2_primary",
        name="Primary Tech Salary",
        owner_id="primary",
        stream_type=IncomeStreamType.W2_SALARY,
        annual_amount_usd=Decimal("220000.00"),
        annual_growth_rate=Decimal("0.03"),
        end_at_retirement=True,
        pretax_401k_contribution_usd=Decimal("23500.00"),
        hsa_contribution_usd=Decimal("8550.00"),
        employer_match_usd=Decimal("10000.00"),
    )

    # Working year (2027 < 2030 retirement)
    y27 = project_income_streams_year(
        year=2027,
        base_year=2027,
        streams=[stream],
        members=_members(),
        filing_status=FilingStatus.MFJ,
        inflation_factor=ONE,
    )
    assert y27.gross_earned_income_usd == Decimal("220000.00")
    assert y27.taxable_ordinary_income_usd == Decimal("187950.00")  # 220k - 23.5k - 8.55k
    assert y27.pretax_401k_contribution_usd == Decimal("23500.00")
    assert y27.hsa_contribution_usd == Decimal("8550.00")
    assert y27.employer_match_usd == Decimal("10000.00")
    # FICA: SS capped at $184,500 * 6.2% ($11,439) + Medicare ($220k - $8.55k) * 1.45% ($3,066.03)
    assert y27.fica_tax_usd == Decimal("14505.03")

    # Retired year (2030 == retirement_date.year -> stops)
    y30 = project_income_streams_year(
        year=2030,
        base_year=2027,
        streams=[stream],
        members=_members(),
        filing_status=FilingStatus.MFJ,
        inflation_factor=ONE,
    )
    assert y30.gross_earned_income_usd == ZERO
    assert y30.fica_tax_usd == ZERO


def test_self_employment_tax_and_50pct_deduction() -> None:
    se = IncomeStreamConfig(
        id="consulting",
        name="Consulting 1099",
        owner_id="spouse",
        stream_type=IncomeStreamType.SELF_EMPLOYMENT,
        annual_amount_usd=Decimal("100000.00"),
        start_year=2027,
        end_year=2035,
    )
    res = project_income_streams_year(
        year=2027,
        base_year=2027,
        streams=[se],
        members=_members(),
        filing_status=FilingStatus.MFJ,
    )
    # 92.35% * 100k = $92,350; SE tax = 15.3% * $92,350 = $14,129.55
    assert res.fica_tax_usd == Decimal("14129.55")
    assert res.se_tax_deduction_usd == Decimal("7064.78")
    assert res.taxable_ordinary_income_usd == Decimal("92935.22")


def test_pension_and_one_time_windfalls() -> None:
    pension = IncomeStreamConfig(
        id="calpers",
        name="State Pension",
        stream_type=IncomeStreamType.PENSION,
        annual_amount_usd=Decimal("36000.00"),
        start_year=2030,
        end_at_retirement=False,
        annual_growth_rate=Decimal("0.02"),
    )
    inheritance = IncomeStreamConfig(
        id="inherit",
        name="Tax-Free Inheritance",
        stream_type=IncomeStreamType.ONE_TIME,
        tax_treatment=IncomeTaxTreatment.TAX_FREE,
        annual_amount_usd=Decimal("150000.00"),
        start_year=2030,
    )
    rsu_ltcg = IncomeStreamConfig(
        id="biz_sale",
        name="Business Sale LTCG",
        stream_type=IncomeStreamType.ONE_TIME,
        tax_treatment=IncomeTaxTreatment.LTCG,
        annual_amount_usd=Decimal("200000.00"),
        start_year=2030,
    )

    y30 = project_income_streams_year(
        year=2030,
        base_year=2027,
        streams=[pension, inheritance, rsu_ltcg],
        members=_members(),
        filing_status=FilingStatus.MFJ,
    )
    assert y30.pension_income_usd == Decimal("36000.00")
    assert y30.tax_free_income_usd == Decimal("150000.00")
    assert y30.ltcg_income_usd == Decimal("200000.00")
    assert y30.fica_tax_usd == ZERO

    # In 2031, one-time streams do not repeat; pension grows by 2%
    y31 = project_income_streams_year(
        year=2031,
        base_year=2027,
        streams=[pension, inheritance, rsu_ltcg],
        members=_members(),
        filing_status=FilingStatus.MFJ,
    )
    assert y31.pension_income_usd == Decimal("36720.00")
    assert y31.tax_free_income_usd == ZERO
    assert y31.ltcg_income_usd == ZERO
