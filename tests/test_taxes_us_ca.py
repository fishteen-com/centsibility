"""Edge-case unit tests for US Federal + California FTB MFJ tax engine."""

from __future__ import annotations

from decimal import Decimal

from centsibility.config import FilingStatus
from centsibility.domain.taxes_us_ca import (
    TaxInput,
    calculate_taxes,
    compute_ca_treasury_exemption,
    compute_form_8606_pro_rata,
    compute_irmaa,
    compute_rmd,
    compute_taxable_social_security_federal,
    rmd_start_age,
)


def test_ltcg_zero_federal_still_taxed_ordinary_in_california() -> None:
    # MFJ with $80k LTCG and $0 ordinary: $80k - $32,200 std = $47,800 taxable (well under $98,900
    # 0% Federal LTCG ceiling), while California taxes all capital gains as ordinary income.
    res = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            long_term_capital_gains=Decimal("80000.00"),
        )
    )
    assert res.federal_ordinary_tax == Decimal("0.00")
    assert res.federal_ltcg_tax == Decimal("0.00")
    assert res.federal_total_tax == Decimal("0.00")
    assert res.ca_taxable_income == Decimal("68588.00")  # 80,000 - 11,412 CA std
    assert res.ca_regular_tax > Decimal("0.00")
    assert res.ca_total_tax == res.ca_regular_tax


def test_ltcg_stacks_on_top_of_ordinary_income_federally() -> None:
    # Ordinary taxable = 90,000 (122,200 - 32,200). 0% LTCG ceiling is 98,900 -> 8,900 at 0%,
    # remaining 11,100 of 20,000 LTCG taxed at 15% = 1,665.00.
    res = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("122200.00"),
            long_term_capital_gains=Decimal("20000.00"),
        )
    )
    assert res.federal_ltcg_tax == Decimal("1665.00")


def test_ca_mhsa_exact_one_million_boundary() -> None:
    # CA MFJ std deduction = 11,412 -> AGI of 1,011,412 => CA taxable = exactly 1,000,000.00
    at_cap = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("1011412.00"),
        )
    )
    assert at_cap.ca_taxable_income == Decimal("1000000.00")
    assert at_cap.ca_mhsa_tax == Decimal("0.00")

    over_by_one = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("1011413.00"),
        )
    )
    assert over_by_one.ca_taxable_income == Decimal("1000001.00")
    assert over_by_one.ca_mhsa_tax == Decimal("0.01")

    over_by_half_m = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("1511412.00"),
        )
    )
    assert over_by_half_m.ca_mhsa_tax == Decimal("5000.00")
    assert over_by_half_m.ca_marginal_rate == Decimal("0.133")  # 12.3% + 1% MHSA


def test_federal_niit_threshold_mfj() -> None:
    # AGI = 280,000 (200k ordinary + 80k LTCG). Excess over 250k = 30k; min(80k, 30k) * 3.8% = 1,140
    res = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("200000.00"),
            long_term_capital_gains=Decimal("80000.00"),
        )
    )
    assert res.federal_niit == Decimal("1140.00")

    # Below $250k -> $0 NIIT
    below = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            long_term_capital_gains=Decimal("249999.00"),
        )
    )
    assert below.federal_niit == Decimal("0.00")


def test_social_security_provisional_income_fed_vs_zero_ca() -> None:
    ss = Decimal("40000.00")
    # Provisional = 10k + 20k = 30k <= 32k -> 0% taxable
    assert compute_taxable_social_security_federal(ss, Decimal("10000.00")) == Decimal("0.00")
    # Provisional = 20k + 20k = 40k (between 32k and 44k) -> 50% * (40k - 32k) = 4,000
    assert compute_taxable_social_security_federal(ss, Decimal("20000.00")) == Decimal("4000.00")
    # High income -> capped at 85% * 40k = 34,000
    assert compute_taxable_social_security_federal(ss, Decimal("100000.00")) == Decimal("34000.00")

    # Full tax run: 85% taxable federally, 0% taxable in CA, and nontaxable SS included in ACA MAGI
    res = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("100000.00"),
            gross_social_security=ss,
        )
    )
    assert res.taxable_social_security_fed == Decimal("34000.00")
    assert res.taxable_social_security_ca == Decimal("0.00")
    assert res.federal_agi == Decimal("134000.00")
    assert res.ca_agi == Decimal("100000.00")
    # ACA MAGI adds back the $6,000 nontaxable SS portion
    assert res.aca_magi == Decimal("140000.00")


def test_ca_treasury_exemption_50_percent_etf_cliff() -> None:
    # Direct Treasury: 100% exempt; 49% ETF: 0% exempt (fails FTB 50% rule); 51% ETF: 51% exempt
    exempt = compute_ca_treasury_exemption(
        direct_treasury_interest=Decimal("5000.00"),
        treasury_etf_distributions=[
            (Decimal("10000.00"), Decimal("0.49")),
            (Decimal("10000.00"), Decimal("0.51")),
            (Decimal("10000.00"), Decimal("0.98")),
        ],
    )
    assert exempt == Decimal("19900.00")  # 5000 + 0 + 5100 + 9800

    res = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("80000.00"),
            us_treasury_direct_interest=Decimal("10000.00"),
            treasury_etf_distributions=((Decimal("10000.00"), Decimal("0.49")),),
        )
    )
    assert res.federal_agi == Decimal("100000.00")
    assert res.ca_treasury_exempt_interest == Decimal("10000.00")
    assert res.ca_agi == Decimal("90000.00")


def test_ca_hsa_non_conformity_tax_drag() -> None:
    without_hsa = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("120000.00"),
        )
    )
    with_hsa = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("120000.00"),
            hsa_ca_taxable_income=Decimal("4000.00"),
        )
    )
    # Federal tax completely unaffected by HSA earnings
    assert with_hsa.federal_total_tax == without_hsa.federal_total_tax
    # California taxes the $4,000 HSA earnings as ordinary income
    assert with_hsa.ca_agi == without_hsa.ca_agi + Decimal("4000.00")
    assert with_hsa.ca_hsa_tax_drag == with_hsa.ca_total_tax - without_hsa.ca_total_tax
    assert with_hsa.ca_hsa_tax_drag > Decimal("200.00")


def test_form_8606_pro_rata_rule() -> None:
    # $20k nondeductible basis across $100k aggregate Traditional IRA balance -> 20% nontaxable
    res = compute_form_8606_pro_rata(
        distribution_amount=Decimal("25000.00"),
        nondeductible_basis=Decimal("20000.00"),
        total_trad_ira_value_including_distribution=Decimal("100000.00"),
    )
    assert res.nontaxable_return_of_basis == Decimal("5000.00")
    assert res.taxable_amount == Decimal("20000.00")
    assert res.remaining_nondeductible_basis == Decimal("15000.00")


def test_form_1116_ftc_fed_vs_no_ftc_ca() -> None:
    # Worldwide taxable = 100k; foreign taxable = 10k (10% ratio); foreign tax paid = 3,500
    # Fed FTC limited to 10% of Fed pre-credit tax; excess carries forward; CA gives $0 credit.
    res = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("122200.00"),
            schedule_e_net_fed=Decimal("10000.00"),
            schedule_e_net_ca=Decimal("10000.00"),
            foreign_taxable_income_usd=Decimal("10000.00"),
            foreign_income_tax_paid_usd=Decimal("3500.00"),
        )
    )
    # Fed taxable = 132,200 - 32,200 = 100,000; Fed pre-credit tax = 24800*.10 + 75200*.12 = 11,504
    # Limit = 11,504 * (10,000 / 100,000) = 1,150.40; carryforward = 3,500 - 1,150.40 = 2,349.60
    assert res.federal_ftc_allowed == Decimal("1150.40")
    assert res.federal_ftc_new_carryforward == Decimal("2349.60")
    assert res.federal_total_tax == Decimal("10353.60")
    # CA uses standard deduction ($11,412 > $3,500 itemized) so foreign tax gives $0 CA benefit
    assert res.ca_used_itemized is False


def test_secure_2_0_rmds() -> None:
    assert rmd_start_age(1950) == 72
    assert rmd_start_age(1958) == 73
    assert rmd_start_age(1960) == 75
    assert rmd_start_age(1982) == 75

    # Born 1958: age 72 -> $0; age 73 -> balance / 26.5
    assert compute_rmd(72, 1958, Decimal("1000000.00")) == Decimal("0.00")
    assert compute_rmd(73, 1958, Decimal("1000000.00")) == Decimal("37735.85")
    # Born 1960: age 74 -> $0; age 75 -> balance / 24.6
    assert compute_rmd(74, 1960, Decimal("1000000.00")) == Decimal("0.00")
    assert compute_rmd(75, 1960, Decimal("1000000.00")) == Decimal("40650.41")
    # Roth IRA / Roth 401k always $0 RMD
    assert compute_rmd(80, 1950, Decimal("1000000.00"), is_roth=True) == Decimal("0.00")


def test_irmaa_two_year_lookback_cliff() -> None:
    # Exactly at MFJ Tier 0 ceiling ($218,000) -> $0 surcharge
    at_cliff = compute_irmaa(Decimal("218000.00"), FilingStatus.MFJ, medicare_enrolled_count=2)
    assert at_cliff.tier_index == 0
    assert at_cliff.total_irmaa_surcharge_annual_usd == Decimal("0.00")

    # $1 over cliff ($218,001) -> full Tier 1 jump for BOTH spouses: (81.20 + 14.50) * 12 * 2
    over_cliff = compute_irmaa(Decimal("218001.00"), FilingStatus.MFJ, medicare_enrolled_count=2)
    assert over_cliff.tier_index == 1
    assert over_cliff.total_irmaa_surcharge_annual_usd == Decimal("2296.80")


def test_early_withdrawal_penalties_10_fed_plus_2_5_ca() -> None:
    res = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("50000.00"),
            early_traditional_withdrawal_unexempt=Decimal("20000.00"),
            unseasoned_roth_conversion_withdrawal=Decimal("10000.00"),
        )
    )
    assert res.federal_early_penalty == Decimal("3000.00")
    assert res.ca_early_penalty == Decimal("750.00")


def test_aca_magi_includes_tax_exempt_muni_interest() -> None:
    res = calculate_taxes(
        TaxInput(
            filing_status=FilingStatus.MFJ,
            ordinary_income=Decimal("60000.00"),
            tax_exempt_muni_interest=Decimal("8000.00"),
        )
    )
    assert res.federal_agi == Decimal("60000.00")
    assert res.aca_magi == Decimal("68000.00")
