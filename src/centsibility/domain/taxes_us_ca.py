"""Pure-Decimal US Federal + California FTB tax engine (MFJ, Single, HOH, MFS — 2026 baseline).

Covers:
- Federal ordinary brackets + stacked LTCG/QD preferential brackets + NIIT (3.8%)
- Schedule D capital loss ST/LT netting, IRC §1211(b) $3k/$1.5k ordinary limit, & carryforward
- OBBBA $6,000 senior deduction (2025–2028) & OBBBA SALT cap schedule ($40k->1%/yr->$10k in 2030)
- California ordinary brackets (1%–12.3%) + 1% Mental Health Services Tax > $1M (unindexed)
- California exemption-credit AGI phase-out & R&TC §17220 (no foreign income tax deduction or FTC)
- California capital gains parity (STCG & LTCG taxed as ordinary income)
- Social Security provisional income taxation (up to 85% Federal, 0% California)
- California US Treasury interest exemption (direct + >=50% qualifying Treasury ETFs)
- California HSA non-conformity annual tax drag & Federal 20% pre-65 non-qualified HSA penalty
- Form 8606 nondeductible Traditional IRA pro-rata basis rule
- Federal Form 1116 Foreign Tax Credit (limitation + carryforward) vs. CA no-FTC / no deduction
- SECURE 2.0 RMDs (age 73 / 75, IRS Uniform Lifetime Table)
- Medicare IRMAA 2-year MAGI lookback (including tax-exempt muni interest) & monthly proration
- Early withdrawal penalties (10% Federal + 2.5% California)
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from functools import lru_cache
from pathlib import Path

import yaml

from centsibility.config import FilingStatus
from centsibility.domain.state_taxes import compute_generic_state_tax
from centsibility.money import ONE, ZERO, ensure_decimal, quantize_cents

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


@dataclass(frozen=True)
class TaxBracket:
    up_to: Decimal | None
    rate: Decimal


@dataclass(frozen=True)
class IrmaaTier:
    up_to: Decimal | None
    part_b_monthly: Decimal
    part_d_monthly: Decimal


@dataclass(frozen=True)
class FederalStatusTable:
    standard_deduction: Decimal
    senior_65_deduction_each: Decimal
    obbba_senior_phaseout_start: Decimal | None
    capital_loss_ordinary_limit: Decimal
    niit_threshold: Decimal
    ss_provisional_tier1: Decimal
    ss_provisional_tier2: Decimal
    ordinary_brackets: tuple[TaxBracket, ...]
    ltcg_brackets: tuple[TaxBracket, ...]


@dataclass(frozen=True)
class CaliforniaStatusTable:
    standard_deduction: Decimal
    personal_exemption_credit_base: Decimal
    personal_exemption_count: int
    senior_exemption_credit_each: Decimal
    exemption_phaseout_threshold: Decimal
    ordinary_brackets: tuple[TaxBracket, ...]


@dataclass(frozen=True)
class TaxTables:
    base_year: int
    fed_early_penalty_rate: Decimal
    fed_hsa_nonqualified_penalty_rate: Decimal
    niit_rate: Decimal
    salt_cap_usd: Decimal
    obbba_salt_base_year: int
    obbba_salt_end_year: int
    obbba_salt_base_cap_usd: Decimal
    obbba_salt_annual_growth_rate: Decimal
    obbba_salt_phaseout_start_usd: Decimal
    obbba_salt_phaseout_rate: Decimal
    obbba_salt_floor_usd: Decimal
    obbba_senior_start_year: int
    obbba_senior_end_year: int
    obbba_senior_deduction_each: Decimal
    obbba_senior_phaseout_rate: Decimal
    ca_early_penalty_rate: Decimal
    ca_mhsa_threshold: Decimal
    ca_mhsa_rate: Decimal
    ca_treasury_etf_min_pct: Decimal
    ca_exemption_phaseout_step_usd: Decimal
    ca_exemption_phaseout_step_mfs_usd: Decimal
    ca_exemption_phaseout_reduction_per_step: Decimal
    medicare_part_b_base_monthly: Decimal
    federal: dict[FilingStatus, FederalStatusTable]
    california: dict[FilingStatus, CaliforniaStatusTable]
    irmaa: dict[FilingStatus, tuple[IrmaaTier, ...]]

    def federal_for(self, filing_status: FilingStatus) -> FederalStatusTable:
        """Return the Federal status table, falling back to SINGLE if unmapped."""
        return self.federal.get(filing_status, self.federal[FilingStatus.SINGLE])

    def california_for(self, filing_status: FilingStatus) -> CaliforniaStatusTable:
        """Return the California status table, falling back to SINGLE if unmapped."""
        return self.california.get(filing_status, self.california[FilingStatus.SINGLE])

    def irmaa_for(self, filing_status: FilingStatus) -> tuple[IrmaaTier, ...]:
        """Return the Medicare IRMAA tier table, falling back to SINGLE if unmapped."""
        return self.irmaa.get(filing_status, self.irmaa[FilingStatus.SINGLE])


def _parse_brackets(raw: list[dict[str, str | None]]) -> tuple[TaxBracket, ...]:
    out: list[TaxBracket] = []
    for item in raw:
        up_to_raw = item["up_to"]
        up_to = None if up_to_raw is None else ensure_decimal(up_to_raw, field_name="up_to")
        rate_raw = item["rate"]
        assert rate_raw is not None
        rate = ensure_decimal(rate_raw, field_name="rate")
        out.append(TaxBracket(up_to=up_to, rate=rate))
    return tuple(out)


@lru_cache(maxsize=2)
def load_tax_tables(path: Path | None = None) -> TaxTables:
    table_path = path or (DATA_DIR / "tax_tables_2026.yaml")
    raw = yaml.safe_load(table_path.read_text(encoding="utf-8"))
    fed_raw = raw["federal"]
    ca_raw = raw["california"]

    fed_map: dict[FilingStatus, FederalStatusTable] = {}
    for status_key, sdata in fed_raw["filing_statuses"].items():
        status = FilingStatus(status_key)
        po_raw = sdata.get("obbba_senior_phaseout_start")
        fed_map[status] = FederalStatusTable(
            standard_deduction=ensure_decimal(sdata["standard_deduction"]),
            senior_65_deduction_each=ensure_decimal(sdata["senior_65_deduction_each"]),
            obbba_senior_phaseout_start=(None if po_raw is None else ensure_decimal(po_raw)),
            capital_loss_ordinary_limit=ensure_decimal(
                sdata.get("capital_loss_ordinary_limit", "3000.00")
            ),
            niit_threshold=ensure_decimal(sdata["niit_threshold"]),
            ss_provisional_tier1=ensure_decimal(sdata["ss_provisional_tier1"]),
            ss_provisional_tier2=ensure_decimal(sdata["ss_provisional_tier2"]),
            ordinary_brackets=_parse_brackets(sdata["ordinary_brackets"]),
            ltcg_brackets=_parse_brackets(sdata["ltcg_brackets"]),
        )

    ca_map: dict[FilingStatus, CaliforniaStatusTable] = {}
    for status_key, sdata in ca_raw["filing_statuses"].items():
        status = FilingStatus(status_key)
        ca_map[status] = CaliforniaStatusTable(
            standard_deduction=ensure_decimal(sdata["standard_deduction"]),
            personal_exemption_credit_base=ensure_decimal(sdata["personal_exemption_credit_base"]),
            personal_exemption_count=int(sdata.get("personal_exemption_count", 1)),
            senior_exemption_credit_each=ensure_decimal(sdata["senior_exemption_credit_each"]),
            exemption_phaseout_threshold=ensure_decimal(
                sdata.get("exemption_phaseout_threshold", "252603.00")
            ),
            ordinary_brackets=_parse_brackets(sdata["ordinary_brackets"]),
        )

    irmaa_map: dict[FilingStatus, tuple[IrmaaTier, ...]] = {}
    for status_key, sdata in raw["medicare_irmaa"]["filing_statuses"].items():
        status = FilingStatus(status_key)
        tiers = tuple(
            IrmaaTier(
                up_to=None if t["up_to"] is None else ensure_decimal(t["up_to"]),
                part_b_monthly=ensure_decimal(t["part_b_monthly"]),
                part_d_monthly=ensure_decimal(t["part_d_monthly"]),
            )
            for t in sdata["tiers"]
        )
        irmaa_map[status] = tiers

    return TaxTables(
        base_year=int(raw["base_year"]),
        fed_early_penalty_rate=ensure_decimal(fed_raw["early_withdrawal_penalty_rate"]),
        fed_hsa_nonqualified_penalty_rate=ensure_decimal(
            fed_raw.get("hsa_nonqualified_penalty_rate", "0.20")
        ),
        niit_rate=ensure_decimal(fed_raw["niit_rate"]),
        salt_cap_usd=ensure_decimal(fed_raw["salt_cap_usd"]),
        obbba_salt_base_year=int(fed_raw.get("obbba_salt_base_year", 2025)),
        obbba_salt_end_year=int(fed_raw.get("obbba_salt_end_year", 2029)),
        obbba_salt_base_cap_usd=ensure_decimal(fed_raw.get("obbba_salt_base_cap_usd", "40000.00")),
        obbba_salt_annual_growth_rate=ensure_decimal(
            fed_raw.get("obbba_salt_annual_growth_rate", "0.01")
        ),
        obbba_salt_phaseout_start_usd=ensure_decimal(
            fed_raw.get("obbba_salt_phaseout_start_usd", "500000.00")
        ),
        obbba_salt_phaseout_rate=ensure_decimal(fed_raw.get("obbba_salt_phaseout_rate", "0.30")),
        obbba_salt_floor_usd=ensure_decimal(fed_raw.get("obbba_salt_floor_usd", "10000.00")),
        obbba_senior_start_year=int(fed_raw.get("obbba_senior_start_year", 2025)),
        obbba_senior_end_year=int(fed_raw.get("obbba_senior_end_year", 2028)),
        obbba_senior_deduction_each=ensure_decimal(
            fed_raw.get("obbba_senior_deduction_each", "6000.00")
        ),
        obbba_senior_phaseout_rate=ensure_decimal(
            fed_raw.get("obbba_senior_phaseout_rate", "0.06")
        ),
        ca_early_penalty_rate=ensure_decimal(ca_raw["early_withdrawal_penalty_rate"]),
        ca_mhsa_threshold=ensure_decimal(ca_raw["mhsa_threshold"]),
        ca_mhsa_rate=ensure_decimal(ca_raw["mhsa_rate"]),
        ca_treasury_etf_min_pct=ensure_decimal(ca_raw["treasury_etf_min_exempt_pct"]),
        ca_exemption_phaseout_step_usd=ensure_decimal(
            ca_raw.get("exemption_credit_phaseout_step_usd", "2500.00")
        ),
        ca_exemption_phaseout_step_mfs_usd=ensure_decimal(
            ca_raw.get("exemption_credit_phaseout_step_mfs_usd", "1250.00")
        ),
        ca_exemption_phaseout_reduction_per_step=ensure_decimal(
            ca_raw.get("exemption_credit_phaseout_reduction_per_step", "6.00")
        ),
        medicare_part_b_base_monthly=ensure_decimal(
            raw["medicare_irmaa"]["part_b_base_monthly_per_person"]
        ),
        federal=fed_map,
        california=ca_map,
        irmaa=irmaa_map,
    )


@lru_cache(maxsize=2)
def load_irs_ult(path: Path | None = None) -> dict[int, Decimal]:
    ult_path = path or (DATA_DIR / "irs_ult.yaml")
    raw = yaml.safe_load(ult_path.read_text(encoding="utf-8"))
    return {int(age): ensure_decimal(div) for age, div in raw["divisors"].items()}


@lru_cache(maxsize=2)
def load_irs_single_life(path: Path | None = None) -> dict[int, Decimal]:
    """Load IRS Publication 590-B Table I Single Life Expectancy divisors (ages 0-120)."""
    table_path = path or (DATA_DIR / "irs_single_life.yaml")
    raw = yaml.safe_load(table_path.read_text(encoding="utf-8"))
    return {int(age): ensure_decimal(div) for age, div in raw["divisors"].items()}


def _resolve_status(
    filing_status: FilingStatus, mapping: Mapping[FilingStatus, object]
) -> FilingStatus:
    if filing_status in mapping:
        return filing_status
    return FilingStatus.SINGLE


def zero_pct_ltcg_gross_ceiling(
    filing_status: FilingStatus,
    *,
    inflation_factor: Decimal = ONE,
    spouses_65_plus: int = 0,
    tables: TaxTables | None = None,
) -> Decimal:
    """Gross AGI ceiling where Federal Long-Term Capital Gains remain in the 0% bracket."""
    tbl = tables or load_tax_tables()
    fed_tbl = tbl.federal_for(filing_status)
    std_ded = quantize_cents(
        (
            fed_tbl.standard_deduction
            + Decimal(max(0, spouses_65_plus)) * fed_tbl.senior_65_deduction_each
        )
        * inflation_factor
    )
    zero_cap = ZERO
    for bracket in fed_tbl.ltcg_brackets:
        if bracket.rate == ZERO and bracket.up_to is not None:
            zero_cap = quantize_cents(bracket.up_to * inflation_factor)
            break
    return quantize_cents(std_ded + zero_cap)


def bracket_ceiling_for_rate(
    filing_status: FilingStatus,
    max_rate: Decimal,
    *,
    inflation_factor: Decimal = ONE,
    spouses_65_plus: int = 0,
    tables: TaxTables | None = None,
) -> Decimal:
    """Return gross ordinary AGI ceiling corresponding to `max_rate` Federal ordinary bracket."""
    tbl = tables or load_tax_tables()
    fed_tbl = tbl.federal_for(filing_status)
    std_ded = quantize_cents(
        (
            fed_tbl.standard_deduction
            + Decimal(max(0, spouses_65_plus)) * fed_tbl.senior_65_deduction_each
        )
        * inflation_factor
    )
    taxable_cap = ZERO
    for bracket in fed_tbl.ordinary_brackets:
        if bracket.rate <= max_rate:
            if bracket.up_to is None:
                return Decimal("100000000.00")
            taxable_cap = quantize_cents(bracket.up_to * inflation_factor)
    return quantize_cents(std_ded + taxable_cap)


def _progressive_tax(
    taxable_income: Decimal,
    brackets: tuple[TaxBracket, ...],
    inflation_factor: Decimal,
) -> tuple[Decimal, Decimal]:
    """Compute progressive bracket tax and marginal rate on taxable_income."""
    income = max(ZERO, ensure_decimal(taxable_income))
    if income <= ZERO:
        return ZERO, brackets[0].rate

    tax = ZERO
    prev_cap = ZERO
    marginal_rate = brackets[0].rate

    for bracket in brackets:
        cap = None if bracket.up_to is None else quantize_cents(bracket.up_to * inflation_factor)
        if cap is None:
            slice_amt = max(ZERO, income - prev_cap)
            tax += slice_amt * bracket.rate
            marginal_rate = bracket.rate
            break
        if income <= cap:
            slice_amt = max(ZERO, income - prev_cap)
            tax += slice_amt * bracket.rate
            marginal_rate = bracket.rate
            break
        slice_amt = max(ZERO, cap - prev_cap)
        tax += slice_amt * bracket.rate
        prev_cap = cap
        marginal_rate = bracket.rate

    return quantize_cents(tax), marginal_rate


def _stacked_ltcg_tax(
    ordinary_taxable_income: Decimal,
    preferential_income: Decimal,
    ltcg_brackets: tuple[TaxBracket, ...],
    inflation_factor: Decimal,
) -> Decimal:
    """Compute Federal LTCG/QD tax stacked on top of ordinary taxable income."""
    pref = max(ZERO, ensure_decimal(preferential_income))
    if pref <= ZERO:
        return ZERO

    base = max(ZERO, ensure_decimal(ordinary_taxable_income))
    top = base + pref
    tax = ZERO
    prev_cap = ZERO

    for bracket in ltcg_brackets:
        cap = None if bracket.up_to is None else quantize_cents(bracket.up_to * inflation_factor)
        band_low = max(base, prev_cap)
        band_high = top if cap is None else min(top, cap)
        if band_high > band_low:
            tax += (band_high - band_low) * bracket.rate
        if cap is None or top <= cap:
            break
        prev_cap = cap

    return quantize_cents(tax)


@dataclass(frozen=True)
class ScheduleDResult:
    """Netted Schedule D capital gains/losses after IRC §1211(b) limit and carryforward split."""

    net_taxable_st_gain: Decimal
    net_taxable_lt_gain: Decimal
    ordinary_loss_deduction: Decimal
    new_st_loss_carryforward: Decimal
    new_lt_loss_carryforward: Decimal

    @property
    def net_capital_income_for_agi(self) -> Decimal:
        return quantize_cents(
            self.net_taxable_st_gain + self.net_taxable_lt_gain - self.ordinary_loss_deduction
        )


def net_schedule_d_capital_gains(
    *,
    short_term_gain_loss: Decimal,
    long_term_gain_loss: Decimal,
    prior_st_loss_carryforward: Decimal = ZERO,
    prior_lt_loss_carryforward: Decimal = ZERO,
    ordinary_loss_limit: Decimal = Decimal("3000.00"),
) -> ScheduleDResult:
    """Apply IRS Schedule D ST/LT netting, IRC §1211(b) ordinary cap, and ST/LT carryforward."""
    net_st = quantize_cents(
        ensure_decimal(short_term_gain_loss) - max(ZERO, ensure_decimal(prior_st_loss_carryforward))
    )
    net_lt = quantize_cents(
        ensure_decimal(long_term_gain_loss) - max(ZERO, ensure_decimal(prior_lt_loss_carryforward))
    )
    cap_limit = max(ZERO, quantize_cents(ensure_decimal(ordinary_loss_limit)))

    combined = quantize_cents(net_st + net_lt)

    if combined >= ZERO:
        if net_st >= ZERO and net_lt >= ZERO:
            return ScheduleDResult(net_st, net_lt, ZERO, ZERO, ZERO)
        if net_st < ZERO:
            # Net ST loss offsets LT gain
            return ScheduleDResult(ZERO, combined, ZERO, ZERO, ZERO)
        # Net LT loss offsets ST gain
        return ScheduleDResult(combined, ZERO, ZERO, ZERO, ZERO)

    # Net overall capital loss: deduct up to $3,000 ($1,500 MFS) against ordinary income.
    # ST loss is consumed first, then LT loss (IRS Schedule D Capital Loss Carryover Worksheet).
    total_loss = abs(combined)
    deducted = min(cap_limit, total_loss)
    st_loss_pool = max(ZERO, -net_st)
    lt_loss_pool = max(ZERO, -net_lt)

    # First, any positive side reduced the opposite loss pool to reach `combined`
    if net_st > ZERO:
        lt_loss_pool = max(ZERO, quantize_cents(lt_loss_pool - net_st))
        st_loss_pool = ZERO
    elif net_lt > ZERO:
        st_loss_pool = max(ZERO, quantize_cents(st_loss_pool - net_lt))
        lt_loss_pool = ZERO

    st_used = min(st_loss_pool, deducted)
    rem_ded = quantize_cents(deducted - st_used)
    lt_used = min(lt_loss_pool, rem_ded)

    return ScheduleDResult(
        net_taxable_st_gain=ZERO,
        net_taxable_lt_gain=ZERO,
        ordinary_loss_deduction=deducted,
        new_st_loss_carryforward=quantize_cents(max(ZERO, st_loss_pool - st_used)),
        new_lt_loss_carryforward=quantize_cents(max(ZERO, lt_loss_pool - lt_used)),
    )


def compute_obbba_salt_cap(
    *,
    tax_year: int,
    filing_status: FilingStatus,
    fed_magi: Decimal,
    tables: TaxTables,
) -> Decimal:
    """Compute statutory OBBBA SALT cap (2025–2029 expanded w/ phase-down; $10k in 2030+)."""
    is_mfs = filing_status is FilingStatus.MFS
    half = Decimal("0.50") if is_mfs else ONE
    floor_cap = quantize_cents(tables.obbba_salt_floor_usd * half)

    if tax_year < tables.obbba_salt_base_year or tax_year > tables.obbba_salt_end_year:
        return floor_cap

    years_since_2025 = tax_year - tables.obbba_salt_base_year
    growth = (ONE + tables.obbba_salt_annual_growth_rate) ** years_since_2025
    base_cap = quantize_cents(tables.obbba_salt_base_cap_usd * growth * half)
    phaseout_start = quantize_cents(tables.obbba_salt_phaseout_start_usd * growth * half)

    excess_magi = max(ZERO, quantize_cents(fed_magi - phaseout_start))
    reduction = quantize_cents(excess_magi * tables.obbba_salt_phaseout_rate)
    return max(floor_cap, quantize_cents(base_cap - reduction))


def compute_obbba_senior_deduction(
    *,
    tax_year: int,
    spouses_age_65_plus: int,
    fed_magi: Decimal,
    fed_tbl: FederalStatusTable,
    tables: TaxTables,
) -> Decimal:
    """Compute OBBBA $6,000/person senior deduction (2025–2028, phased out at 6% over threshold)."""
    if (
        spouses_age_65_plus <= 0
        or tax_year < tables.obbba_senior_start_year
        or tax_year > tables.obbba_senior_end_year
        or fed_tbl.obbba_senior_phaseout_start is None
    ):
        return ZERO

    base_ded = quantize_cents(Decimal(spouses_age_65_plus) * tables.obbba_senior_deduction_each)
    excess = max(ZERO, quantize_cents(fed_magi - fed_tbl.obbba_senior_phaseout_start))
    reduction = quantize_cents(excess * tables.obbba_senior_phaseout_rate)
    return max(ZERO, quantize_cents(base_ded - reduction))


def compute_ca_exemption_credit(
    *,
    ca_agi: Decimal,
    spouses_age_65_plus: int,
    filing_status: FilingStatus,
    ca_tbl: CaliforniaStatusTable,
    tables: TaxTables,
    inflation_factor: Decimal,
) -> Decimal:
    """Compute California FTB 540 personal + senior exemption credit with AGI phase-out."""
    senior_cnt = max(0, spouses_age_65_plus)
    base_credit = quantize_cents(
        (
            ca_tbl.personal_exemption_credit_base
            + Decimal(senior_cnt) * ca_tbl.senior_exemption_credit_each
        )
        * inflation_factor
    )
    threshold = quantize_cents(ca_tbl.exemption_phaseout_threshold * inflation_factor)
    if ca_agi <= threshold:
        return base_credit

    step = (
        tables.ca_exemption_phaseout_step_mfs_usd
        if filing_status is FilingStatus.MFS
        else tables.ca_exemption_phaseout_step_usd
    )
    excess = ca_agi - threshold
    steps_over = (
        int((excess / step).to_integral_value(rounding=ROUND_CEILING)) if step > ZERO else 0
    )
    total_exemptions = ca_tbl.personal_exemption_count + senior_cnt
    reduction = quantize_cents(
        Decimal(steps_over)
        * tables.ca_exemption_phaseout_reduction_per_step
        * Decimal(total_exemptions)
    )
    return max(ZERO, quantize_cents(base_credit - reduction))


def compute_taxable_social_security_federal(
    gross_ss: Decimal,
    other_agi_plus_tax_exempt: Decimal,
    filing_status: FilingStatus = FilingStatus.MFJ,
    tables: TaxTables | None = None,
) -> Decimal:
    """IRC §86 Social Security provisional-income taxation (0% / up to 50% / up to 85%)."""
    ss = max(ZERO, ensure_decimal(gross_ss, field_name="gross_ss"))
    if ss <= ZERO:
        return ZERO

    tbl = tables or load_tax_tables()
    status = _resolve_status(filing_status, tbl.federal)
    fed_tbl = tbl.federal[status]

    other = ensure_decimal(other_agi_plus_tax_exempt, field_name="other_agi_plus_tax_exempt")
    provisional = other + (Decimal("0.50") * ss)
    t1 = fed_tbl.ss_provisional_tier1
    t2 = fed_tbl.ss_provisional_tier2

    if provisional <= t1:
        return ZERO
    if provisional <= t2:
        taxable = min(Decimal("0.50") * ss, Decimal("0.50") * (provisional - t1))
        return quantize_cents(taxable)

    tier1_max = min(Decimal("0.50") * ss, Decimal("0.50") * (t2 - t1))
    taxable = min(
        Decimal("0.85") * ss,
        Decimal("0.85") * (provisional - t2) + tier1_max,
    )
    return quantize_cents(taxable)


def compute_ca_treasury_exemption(
    direct_treasury_interest: Decimal,
    treasury_etf_distributions: list[tuple[Decimal, Decimal]] | tuple[tuple[Decimal, Decimal], ...],
    min_etf_threshold: Decimal = Decimal("0.50"),
) -> Decimal:
    """Compute California-exempt US Treasury interest (direct + >=50% qualifying Treasury ETFs)."""
    exempt = max(ZERO, ensure_decimal(direct_treasury_interest, field_name="direct_interest"))
    threshold = ensure_decimal(min_etf_threshold, field_name="min_etf_threshold")

    for amount_raw, pct_raw in treasury_etf_distributions:
        amount = max(ZERO, ensure_decimal(amount_raw, field_name="etf_distribution"))
        pct = ensure_decimal(pct_raw, field_name="etf_exempt_pct")
        if pct < ZERO or pct > ONE:
            raise ValueError(f"ETF exempt pct must be in [0, 1], got {pct}")
        if pct >= threshold:
            exempt += amount * pct

    return quantize_cents(exempt)


@dataclass(frozen=True)
class Form8606Result:
    nontaxable_return_of_basis: Decimal
    taxable_amount: Decimal
    remaining_nondeductible_basis: Decimal


def compute_form_8606_pro_rata(
    distribution_amount: Decimal,
    nondeductible_basis: Decimal,
    total_trad_ira_value_including_distribution: Decimal,
) -> Form8606Result:
    """Apply IRS Form 8606 pro-rata rule to Traditional IRA withdrawals/conversions."""
    dist = max(ZERO, ensure_decimal(distribution_amount, field_name="distribution_amount"))
    basis = max(ZERO, ensure_decimal(nondeductible_basis, field_name="nondeductible_basis"))
    total_val = max(
        ZERO,
        ensure_decimal(
            total_trad_ira_value_including_distribution,
            field_name="total_trad_ira_value_including_distribution",
        ),
    )

    if dist <= ZERO or basis <= ZERO or total_val <= ZERO:
        return Form8606Result(
            nontaxable_return_of_basis=ZERO,
            taxable_amount=quantize_cents(dist),
            remaining_nondeductible_basis=quantize_cents(basis),
        )

    ratio = min(ONE, basis / total_val)
    nontaxable = quantize_cents(min(basis, dist * ratio))
    taxable = quantize_cents(max(ZERO, dist - nontaxable))
    remaining = quantize_cents(max(ZERO, basis - nontaxable))
    return Form8606Result(
        nontaxable_return_of_basis=nontaxable,
        taxable_amount=taxable,
        remaining_nondeductible_basis=remaining,
    )


def rmd_start_age(birth_year: int) -> int:
    """SECURE 2.0 RMD starting age: 73 (1951-1959), 75 (1960+), 72 (<=1950)."""
    if birth_year >= 1960:
        return 75
    if birth_year >= 1951:
        return 73
    return 72


def compute_rmd(
    age: int,
    birth_year: int,
    prior_year_end_balance: Decimal,
    *,
    is_roth: bool = False,
) -> Decimal:
    """Compute SECURE 2.0 Required Minimum Distribution using the IRS Uniform Lifetime Table."""
    if is_roth:
        return ZERO
    bal = max(ZERO, ensure_decimal(prior_year_end_balance, field_name="prior_year_end_balance"))
    if bal <= ZERO or age < rmd_start_age(birth_year):
        return ZERO

    ult = load_irs_ult()
    capped_age = min(max(age, 72), 120)
    divisor = ult[capped_age]
    return quantize_cents(bal / divisor)


@dataclass(frozen=True)
class IrmaaResult:
    tier_index: int
    part_b_base_annual_usd: Decimal
    part_b_surcharge_annual_usd: Decimal
    part_d_surcharge_annual_usd: Decimal
    total_irmaa_surcharge_annual_usd: Decimal
    total_medicare_part_b_and_irmaa_annual_usd: Decimal


def compute_irmaa(
    magi_two_years_ago: Decimal,
    filing_status: FilingStatus = FilingStatus.MFJ,
    medicare_enrolled_count: int = 2,
    inflation_factor: Decimal = ONE,
    tables: TaxTables | None = None,
    medicare_person_months: int | None = None,
) -> IrmaaResult:
    """Compute annual Medicare Part B + Part D IRMAA cliff surcharges from 2-year lookback MAGI."""
    person_months = (
        medicare_person_months
        if medicare_person_months is not None
        else 12 * max(0, medicare_enrolled_count)
    )
    if person_months <= 0:
        return IrmaaResult(
            tier_index=0,
            part_b_base_annual_usd=ZERO,
            part_b_surcharge_annual_usd=ZERO,
            part_d_surcharge_annual_usd=ZERO,
            total_irmaa_surcharge_annual_usd=ZERO,
            total_medicare_part_b_and_irmaa_annual_usd=ZERO,
        )

    tbl = tables or load_tax_tables()
    status = _resolve_status(filing_status, tbl.irmaa)
    tiers = tbl.irmaa[status]
    magi = max(ZERO, ensure_decimal(magi_two_years_ago, field_name="magi_two_years_ago"))
    inf = ensure_decimal(inflation_factor, field_name="inflation_factor")

    matched_idx = len(tiers) - 1
    matched_tier = tiers[-1]
    for idx, tier in enumerate(tiers):
        if tier.up_to is None:
            matched_idx = idx
            matched_tier = tier
            break
        threshold = quantize_cents(tier.up_to * inf)
        if magi <= threshold:
            matched_idx = idx
            matched_tier = tier
            break

    months_x_people = Decimal(person_months)
    part_b_base = quantize_cents(tbl.medicare_part_b_base_monthly * inf * months_x_people)
    part_b_sur = quantize_cents(matched_tier.part_b_monthly * inf * months_x_people)
    part_d_sur = quantize_cents(matched_tier.part_d_monthly * inf * months_x_people)
    total_sur = quantize_cents(part_b_sur + part_d_sur)
    return IrmaaResult(
        tier_index=matched_idx,
        part_b_base_annual_usd=part_b_base,
        part_b_surcharge_annual_usd=part_b_sur,
        part_d_surcharge_annual_usd=part_d_sur,
        total_irmaa_surcharge_annual_usd=total_sur,
        total_medicare_part_b_and_irmaa_annual_usd=quantize_cents(part_b_base + total_sur),
    )


@dataclass(frozen=True)
class TaxInput:
    """Complete annual tax inputs for Federal + California calculation."""

    tax_year: int = 2026
    filing_status: FilingStatus = FilingStatus.MFJ
    inflation_factor: Decimal = ONE

    # Ordinary income excluding Social Security, Schedule E, and Treasury interest
    ordinary_income: Decimal = ZERO
    ordinary_investment_interest: Decimal = ZERO
    short_term_capital_gains: Decimal = ZERO
    long_term_capital_gains: Decimal = ZERO
    prior_st_loss_carryforward: Decimal = ZERO
    prior_lt_loss_carryforward: Decimal = ZERO
    qualified_dividends: Decimal = ZERO

    # US Treasury interest (subject to Fed ordinary tax, exempt in CA if qualifying)
    us_treasury_direct_interest: Decimal = ZERO
    treasury_etf_distributions: tuple[tuple[Decimal, Decimal], ...] = field(default_factory=tuple)

    # Tax-exempt municipal bond interest (counts in SS provisional income, IRMAA, & ACA MAGI)
    tax_exempt_muni_interest: Decimal = ZERO
    # Fraction of muni interest from California bonds (1.0 = all CA-exempt; 0.0 = out-of-state)
    ca_exempt_muni_interest_pct: Decimal = ONE

    # Social Security
    gross_social_security: Decimal = ZERO

    # Rental Schedule E net taxable income (separate Fed vs CA due to 30-yr vs 40-yr ADS & PALs)
    schedule_e_net_fed: Decimal = ZERO
    schedule_e_net_ca: Decimal = ZERO

    # California HSA non-conformity (interest + dividends + realized gains inside HSA)
    hsa_ca_taxable_income: Decimal = ZERO
    # Non-qualified HSA withdrawals (Federal ordinary income; pre-65 also incurs 20% Fed penalty;
    # CA already taxed HSA contributions/earnings so distributions are excluded from CA AGI)
    hsa_nonqualified_withdrawal_total: Decimal = ZERO
    hsa_nonqualified_withdrawal_pre65: Decimal = ZERO

    # Foreign Tax Credit (Form 1116 Fed; CA disallows both FTC and deduction per R&TC §17220)
    foreign_taxable_income_usd: Decimal = ZERO
    foreign_income_tax_paid_usd: Decimal = ZERO
    prior_ftc_carryforward_usd: Decimal = ZERO

    # Deductions
    mortgage_interest_paid_fed: Decimal = ZERO
    mortgage_interest_paid_ca: Decimal = ZERO
    property_tax_paid: Decimal = ZERO
    state_local_income_tax_paid: Decimal = ZERO
    other_itemized_deductions: Decimal = ZERO

    # Early withdrawal penalties (<59.5 unexempt Traditional or unseasoned Roth conversion)
    early_traditional_withdrawal_unexempt: Decimal = ZERO
    unseasoned_roth_conversion_withdrawal: Decimal = ZERO

    # Senior / Medicare / IRMAA
    spouses_age_65_plus: int = 0
    medicare_enrolled_count: int = 0
    medicare_person_months: int | None = None
    magi_two_years_ago: Decimal = ZERO

    # Multi-state & local tax configuration (defaults to CA for backwards compatibility)
    state_code: str = "CA"
    custom_state_effective_rate: Decimal | None = None
    local_tax_rate: Decimal = ZERO
    # Traditional IRA/401k/pension distributions eligible for state exemptions (IL/PA/IA/MS)
    retirement_distributions_exemptable: Decimal = ZERO
    # Pre-computed FICA / SE tax (included in total tax & cashflow when earned income is present)
    fica_tax_usd: Decimal = ZERO


@dataclass(frozen=True)
class TaxResult:
    tax_year: int
    filing_status: FilingStatus

    # Income & MAGI summary
    federal_agi: Decimal
    federal_magi: Decimal
    aca_magi: Decimal
    taxable_social_security_fed: Decimal
    taxable_social_security_ca: Decimal

    # Federal breakdown
    federal_deduction_used: Decimal
    federal_used_itemized: bool
    federal_taxable_income: Decimal
    federal_ordinary_tax: Decimal
    federal_ltcg_tax: Decimal
    federal_niit: Decimal
    federal_ftc_allowed: Decimal
    federal_ftc_new_carryforward: Decimal
    federal_early_penalty: Decimal
    federal_total_tax: Decimal
    federal_marginal_ordinary_rate: Decimal

    # California breakdown
    ca_treasury_exempt_interest: Decimal
    ca_agi: Decimal
    ca_deduction_used: Decimal
    ca_used_itemized: bool
    ca_taxable_income: Decimal
    ca_regular_tax: Decimal
    ca_mhsa_tax: Decimal
    ca_hsa_tax_drag: Decimal
    ca_early_penalty: Decimal
    ca_total_tax: Decimal
    ca_marginal_rate: Decimal

    # Medicare IRMAA
    irmaa: IrmaaResult

    # Combined totals
    total_income_tax_and_penalties: Decimal
    total_tax_penalties_and_irmaa: Decimal

    # Extended tracking (Schedule D carryforwards, IRMAA MAGI w/ muni, OBBBA senior ded)
    irmaa_magi: Decimal = ZERO
    obbba_senior_deduction_used: Decimal = ZERO
    capital_loss_ordinary_deduction: Decimal = ZERO
    capital_loss_carryforward_st: Decimal = ZERO
    capital_loss_carryforward_lt: Decimal = ZERO
    net_taxable_st_gain: Decimal = ZERO
    net_taxable_lt_gain: Decimal = ZERO
    state_code: str = "CA"
    fica_tax: Decimal = ZERO

    @property
    def state_agi(self) -> Decimal:
        return self.ca_agi

    @property
    def state_taxable_income(self) -> Decimal:
        return self.ca_taxable_income

    @property
    def state_total_tax(self) -> Decimal:
        return self.ca_total_tax

    @property
    def state_marginal_rate(self) -> Decimal:
        return self.ca_marginal_rate

    @property
    def state_treasury_exempt_interest(self) -> Decimal:
        return self.ca_treasury_exempt_interest

    @property
    def state_hsa_tax_drag(self) -> Decimal:
        return self.ca_hsa_tax_drag

    @property
    def state_early_penalty(self) -> Decimal:
        return self.ca_early_penalty

    @property
    def taxable_social_security_state(self) -> Decimal:
        return self.taxable_social_security_ca


def _compute_ca_tax_components(
    *,
    ca_agi: Decimal,
    ca_deduction: Decimal,
    ca_exemption_credit: Decimal,
    ca_tbl: CaliforniaStatusTable,
    mhsa_threshold: Decimal,
    mhsa_rate: Decimal,
    inflation_factor: Decimal,
) -> tuple[Decimal, Decimal, Decimal, Decimal]:
    """Return (ca_taxable, ca_regular_tax_after_credit, ca_mhsa, ca_marginal_rate)."""
    ca_taxable = max(ZERO, quantize_cents(ca_agi - ca_deduction))
    raw_ca_tax, ca_marginal = _progressive_tax(
        ca_taxable, ca_tbl.ordinary_brackets, inflation_factor
    )
    ca_regular = max(ZERO, quantize_cents(raw_ca_tax - ca_exemption_credit))
    ca_mhsa = quantize_cents(max(ZERO, ca_taxable - mhsa_threshold) * mhsa_rate)
    if ca_taxable > mhsa_threshold:
        ca_marginal = ca_marginal + mhsa_rate
    return ca_taxable, ca_regular, ca_mhsa, ca_marginal


def calculate_taxes(inp: TaxInput, tables: TaxTables | None = None) -> TaxResult:
    """Compute exact Federal + CA income tax, NIIT, MHSA, FTC, HSA drag, penalties, and IRMAA."""
    tbl = tables or load_tax_tables()
    status_fed = _resolve_status(inp.filing_status, tbl.federal)
    status_ca = _resolve_status(inp.filing_status, tbl.california)
    fed_tbl = tbl.federal[status_fed]
    ca_tbl = tbl.california[status_ca]
    inf = ensure_decimal(inp.inflation_factor, field_name="inflation_factor")

    etf_total_interest = sum(
        (max(ZERO, ensure_decimal(amt)) for amt, _ in inp.treasury_etf_distributions), ZERO
    )
    total_treasury_interest = quantize_cents(
        max(ZERO, ensure_decimal(inp.us_treasury_direct_interest)) + etf_total_interest
    )
    ca_treasury_exempt = compute_ca_treasury_exemption(
        inp.us_treasury_direct_interest,
        inp.treasury_etf_distributions,
        min_etf_threshold=tbl.ca_treasury_etf_min_pct,
    )

    # Schedule D ST/LT netting + IRC §1211(b) $3k ($1.5k MFS) capital loss limit & carryforward
    sched_d = net_schedule_d_capital_gains(
        short_term_gain_loss=inp.short_term_capital_gains,
        long_term_gain_loss=inp.long_term_capital_gains,
        prior_st_loss_carryforward=inp.prior_st_loss_carryforward,
        prior_lt_loss_carryforward=inp.prior_lt_loss_carryforward,
        ordinary_loss_limit=fed_tbl.capital_loss_ordinary_limit,
    )

    hsa_nonqual_total = max(ZERO, ensure_decimal(inp.hsa_nonqualified_withdrawal_total))
    hsa_nonqual_pre65 = max(ZERO, ensure_decimal(inp.hsa_nonqualified_withdrawal_pre65))
    hsa_nonqual_income = max(hsa_nonqual_total, hsa_nonqual_pre65)

    ordinary_ex_ss_fed = (
        ensure_decimal(inp.ordinary_income)
        + hsa_nonqual_income
        + ensure_decimal(inp.ordinary_investment_interest)
        + total_treasury_interest
        + sched_d.net_taxable_st_gain
        - sched_d.ordinary_loss_deduction
        + ensure_decimal(inp.schedule_e_net_fed)
    )
    preferential_income = max(
        ZERO,
        ensure_decimal(inp.qualified_dividends) + sched_d.net_taxable_lt_gain,
    )

    muni_interest = max(ZERO, ensure_decimal(inp.tax_exempt_muni_interest))
    other_agi_for_ss = ordinary_ex_ss_fed + preferential_income + muni_interest
    taxable_ss_fed = compute_taxable_social_security_federal(
        inp.gross_social_security,
        other_agi_for_ss,
        filing_status=inp.filing_status,
        tables=tbl,
    )
    taxable_ss_ca = ZERO  # California exempts 100% of Social Security benefits

    fed_agi = quantize_cents(ordinary_ex_ss_fed + preferential_income + taxable_ss_fed)
    fed_magi = fed_agi
    # SSA IRMAA MAGI = Federal AGI + tax-exempt municipal bond interest (42 U.S.C. §1395r(i)(4))
    irmaa_magi = quantize_cents(fed_agi + muni_interest)
    nontaxable_ss = max(ZERO, ensure_decimal(inp.gross_social_security) - taxable_ss_fed)
    aca_magi = quantize_cents(fed_agi + muni_interest + nontaxable_ss)

    # Federal deductions (standard vs. itemized with OBBBA SALT cap + OBBBA senior deduction)
    fed_std = quantize_cents(
        (
            fed_tbl.standard_deduction
            + Decimal(max(0, inp.spouses_age_65_plus)) * fed_tbl.senior_65_deduction_each
        )
        * inf
    )
    salt_cap = compute_obbba_salt_cap(
        tax_year=inp.tax_year,
        filing_status=inp.filing_status,
        fed_magi=fed_magi,
        tables=tbl,
    )
    salt_deductible = min(
        salt_cap,
        max(ZERO, ensure_decimal(inp.property_tax_paid))
        + max(ZERO, ensure_decimal(inp.state_local_income_tax_paid)),
    )
    fed_itemized = quantize_cents(
        max(ZERO, ensure_decimal(inp.mortgage_interest_paid_fed))
        + salt_deductible
        + max(ZERO, ensure_decimal(inp.other_itemized_deductions))
    )
    fed_used_itemized = fed_itemized > fed_std
    obbba_senior_ded = compute_obbba_senior_deduction(
        tax_year=inp.tax_year,
        spouses_age_65_plus=max(0, inp.spouses_age_65_plus),
        fed_magi=fed_magi,
        fed_tbl=fed_tbl,
        tables=tbl,
    )
    fed_deduction = quantize_cents(
        (fed_itemized if fed_used_itemized else fed_std) + obbba_senior_ded
    )

    fed_taxable_total = max(ZERO, quantize_cents(fed_agi - fed_deduction))
    # Deduction reduces ordinary income first, then preferential LTCG/QD
    fed_ordinary_gross = max(ZERO, ordinary_ex_ss_fed + taxable_ss_fed)
    fed_ordinary_taxable = max(ZERO, quantize_cents(fed_ordinary_gross - fed_deduction))
    fed_pref_taxable = max(ZERO, quantize_cents(fed_taxable_total - fed_ordinary_taxable))

    fed_ord_tax, fed_marginal = _progressive_tax(
        fed_ordinary_taxable, fed_tbl.ordinary_brackets, inf
    )
    fed_ltcg_tax = _stacked_ltcg_tax(
        fed_ordinary_taxable, fed_pref_taxable, fed_tbl.ltcg_brackets, inf
    )
    fed_pre_credit_tax = quantize_cents(fed_ord_tax + fed_ltcg_tax)

    # Federal Form 1116 Foreign Tax Credit (passive category limitation + carryforward)
    foreign_tax_paid = max(ZERO, ensure_decimal(inp.foreign_income_tax_paid_usd))
    prior_ftc = max(ZERO, ensure_decimal(inp.prior_ftc_carryforward_usd))
    ftc_pool = quantize_cents(foreign_tax_paid + prior_ftc)
    foreign_taxable = max(ZERO, ensure_decimal(inp.foreign_taxable_income_usd))

    if fed_taxable_total > ZERO and foreign_taxable > ZERO and ftc_pool > ZERO:
        foreign_ratio = min(ONE, foreign_taxable / fed_taxable_total)
        ftc_limit = quantize_cents(fed_pre_credit_tax * foreign_ratio)
        ftc_allowed = min(ftc_pool, ftc_limit, fed_pre_credit_tax)
    else:
        ftc_allowed = ZERO
    ftc_new_carryforward = quantize_cents(max(ZERO, ftc_pool - ftc_allowed))

    # Federal NIIT (3.8% on net investment income over unindexed $250k/$200k/$125k MAGI)
    nii = max(
        ZERO,
        ensure_decimal(inp.ordinary_investment_interest)
        + total_treasury_interest
        + sched_d.net_capital_income_for_agi
        + ensure_decimal(inp.qualified_dividends)
        + max(ZERO, ensure_decimal(inp.schedule_e_net_fed)),
    )
    niit_excess = max(ZERO, fed_magi - fed_tbl.niit_threshold)
    fed_niit = quantize_cents(min(nii, niit_excess) * tbl.niit_rate)

    # Early withdrawal penalties (10% Federal + 2.5% CA) + 20% Federal non-qualified HSA (<65)
    penalty_base = max(ZERO, ensure_decimal(inp.early_traditional_withdrawal_unexempt)) + max(
        ZERO, ensure_decimal(inp.unseasoned_roth_conversion_withdrawal)
    )
    fed_early_penalty = quantize_cents(
        penalty_base * tbl.fed_early_penalty_rate
        + hsa_nonqual_pre65 * tbl.fed_hsa_nonqualified_penalty_rate
    )
    ca_early_penalty = quantize_cents(penalty_base * tbl.ca_early_penalty_rate)

    fed_total_tax = quantize_cents(fed_pre_credit_tax - ftc_allowed + fed_niit + fed_early_penalty)

    # State income tax: full-fidelity CA FTB engine for CA, or data-driven multi-state engine
    state_code = inp.state_code.strip().upper() or "CA"
    use_ca_engine = state_code == "CA" and inp.custom_state_effective_rate is None
    if use_ca_engine:
        hsa_ca_income = max(ZERO, ensure_decimal(inp.hsa_ca_taxable_income))
        ca_exempt_muni_pct = min(ONE, max(ZERO, ensure_decimal(inp.ca_exempt_muni_interest_pct)))
        ca_taxable_muni = quantize_cents(muni_interest * (ONE - ca_exempt_muni_pct))
        schedule_e_ca_diff = ensure_decimal(inp.schedule_e_net_ca) - ensure_decimal(
            inp.schedule_e_net_fed
        )
        ca_agi_without_hsa = quantize_cents(
            fed_agi
            - taxable_ss_fed
            - ca_treasury_exempt
            - hsa_nonqual_income  # CA ignores HSA tax-wrapper; distributions are non-taxable in CA
            + ca_taxable_muni
            + schedule_e_ca_diff
        )
        ca_agi = quantize_cents(ca_agi_without_hsa + hsa_ca_income)

        ca_std = quantize_cents(ca_tbl.standard_deduction * inf)
        # CA allows property tax (no $10k SALT cap) and mortgage interest up to $1M.
        # Per CA R&TC §17220, foreign income taxes are NEVER deductible and earn $0 CA credit.
        ca_itemized = quantize_cents(
            max(ZERO, ensure_decimal(inp.mortgage_interest_paid_ca))
            + max(ZERO, ensure_decimal(inp.property_tax_paid))
            + max(ZERO, ensure_decimal(inp.other_itemized_deductions))
        )
        ca_used_itemized = ca_itemized > ca_std
        ca_deduction = ca_itemized if ca_used_itemized else ca_std

        def _ca_tax_for_agi(target_agi: Decimal) -> tuple[Decimal, Decimal, Decimal, Decimal]:
            ex_credit = compute_ca_exemption_credit(
                ca_agi=target_agi,
                spouses_age_65_plus=max(0, inp.spouses_age_65_plus),
                filing_status=inp.filing_status,
                ca_tbl=ca_tbl,
                tables=tbl,
                inflation_factor=inf,
            )
            return _compute_ca_tax_components(
                ca_agi=target_agi,
                ca_deduction=ca_deduction,
                ca_exemption_credit=ex_credit,
                ca_tbl=ca_tbl,
                mhsa_threshold=tbl.ca_mhsa_threshold,
                mhsa_rate=tbl.ca_mhsa_rate,
                inflation_factor=inf,
            )

        ca_taxable, ca_regular, ca_mhsa, ca_marginal = _ca_tax_for_agi(ca_agi)

        if hsa_ca_income > ZERO:
            _, ca_reg_no_hsa, ca_mhsa_no_hsa, _ = _ca_tax_for_agi(ca_agi_without_hsa)
            ca_hsa_drag = quantize_cents((ca_regular + ca_mhsa) - (ca_reg_no_hsa + ca_mhsa_no_hsa))
        else:
            ca_hsa_drag = ZERO

        local_rate = max(ZERO, ensure_decimal(inp.local_tax_rate))
        if local_rate > ZERO and ca_taxable > ZERO:
            ca_regular = quantize_cents(ca_regular + ca_taxable * local_rate)
            ca_marginal = ca_marginal + local_rate

        ca_total_tax = quantize_cents(ca_regular + ca_mhsa + ca_early_penalty)
    else:
        st_comp = compute_generic_state_tax(
            state_code=state_code,
            filing_status=inp.filing_status,
            fed_agi=fed_agi,
            taxable_ss_fed=taxable_ss_fed,
            treasury_interest_total=total_treasury_interest,
            net_ltcg=sched_d.net_taxable_lt_gain,
            muni_interest=muni_interest,
            state_exempt_muni_pct=ensure_decimal(inp.ca_exempt_muni_interest_pct),
            hsa_nonconforming_income=max(ZERO, ensure_decimal(inp.hsa_ca_taxable_income)),
            hsa_nonqual_income=hsa_nonqual_income,
            retirement_distributions_exemptable=ensure_decimal(
                inp.retirement_distributions_exemptable
            ),
            penalty_base=penalty_base,
            inflation_factor=inf,
            custom_effective_rate=inp.custom_state_effective_rate,
            local_tax_rate=inp.local_tax_rate,
        )
        ca_treasury_exempt = st_comp.state_treasury_exempt_interest
        taxable_ss_ca = st_comp.taxable_social_security_state
        ca_agi = st_comp.state_agi
        ca_deduction = st_comp.state_deduction_used
        ca_used_itemized = st_comp.state_used_itemized
        ca_taxable = st_comp.state_taxable_income
        ca_regular = st_comp.state_regular_tax
        ca_mhsa = st_comp.state_surtax
        ca_hsa_drag = st_comp.state_hsa_tax_drag
        ca_early_penalty = st_comp.state_early_penalty
        ca_total_tax = st_comp.state_total_tax
        ca_marginal = st_comp.state_marginal_rate

    irmaa = compute_irmaa(
        magi_two_years_ago=inp.magi_two_years_ago,
        filing_status=inp.filing_status,
        medicare_enrolled_count=inp.medicare_enrolled_count,
        medicare_person_months=inp.medicare_person_months,
        inflation_factor=inf,
        tables=tbl,
    )

    fica_tax = quantize_cents(max(ZERO, ensure_decimal(inp.fica_tax_usd)))
    total_tax_and_pen = quantize_cents(fed_total_tax + ca_total_tax + fica_tax)
    total_all = quantize_cents(total_tax_and_pen + irmaa.total_irmaa_surcharge_annual_usd)

    return TaxResult(
        tax_year=inp.tax_year,
        filing_status=inp.filing_status,
        federal_agi=fed_agi,
        federal_magi=fed_magi,
        aca_magi=aca_magi,
        taxable_social_security_fed=taxable_ss_fed,
        taxable_social_security_ca=taxable_ss_ca,
        federal_deduction_used=fed_deduction,
        federal_used_itemized=fed_used_itemized,
        federal_taxable_income=fed_taxable_total,
        federal_ordinary_tax=fed_ord_tax,
        federal_ltcg_tax=fed_ltcg_tax,
        federal_niit=fed_niit,
        federal_ftc_allowed=ftc_allowed,
        federal_ftc_new_carryforward=ftc_new_carryforward,
        federal_early_penalty=fed_early_penalty,
        federal_total_tax=fed_total_tax,
        federal_marginal_ordinary_rate=fed_marginal,
        ca_treasury_exempt_interest=ca_treasury_exempt,
        ca_agi=ca_agi,
        ca_deduction_used=ca_deduction,
        ca_used_itemized=ca_used_itemized,
        ca_taxable_income=ca_taxable,
        ca_regular_tax=ca_regular,
        ca_mhsa_tax=ca_mhsa,
        ca_hsa_tax_drag=ca_hsa_drag,
        ca_early_penalty=ca_early_penalty,
        ca_total_tax=ca_total_tax,
        ca_marginal_rate=ca_marginal,
        irmaa=irmaa,
        total_income_tax_and_penalties=total_tax_and_pen,
        total_tax_penalties_and_irmaa=total_all,
        irmaa_magi=irmaa_magi,
        obbba_senior_deduction_used=obbba_senior_ded,
        capital_loss_ordinary_deduction=sched_d.ordinary_loss_deduction,
        capital_loss_carryforward_st=sched_d.new_st_loss_carryforward,
        capital_loss_carryforward_lt=sched_d.new_lt_loss_carryforward,
        net_taxable_st_gain=sched_d.net_taxable_st_gain,
        net_taxable_lt_gain=sched_d.net_taxable_lt_gain,
        state_code=state_code,
        fica_tax=fica_tax,
    )
