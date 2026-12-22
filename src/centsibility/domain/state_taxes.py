"""Data-driven US State Income Tax engine for all 50 states + DC.

California ("CA") continues to use the dedicated full-fidelity FTB calculator in
`taxes_us_ca.py`. All other states use declarative YAML profiles in `data/state_taxes.yaml`
covering:
- No-income-tax states (AK, FL, NV, NH, SD, TN, TX, WA, WY) + WA LTCG excise tax
- Flat-tax states (AZ, CO, GA, ID, IL, IN, IA, KY, LA, MA, MI, MS, NC, PA, UT, etc.)
- Progressive-bracket states (NY, NJ, OR, VA, MD, MN, CT, DC, WI, OH, DE, HI, etc.)
- State-specific rules: Social Security exemption, US Treasury interest exemption,
  retirement distribution exemption (IL/IA/MS/PA), HSA non-conformity (CA/NJ),
  millionaire surtaxes (MA), optional local/city tax, and custom effective-rate override.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from centsibility.config import FilingStatus
from centsibility.money import ONE, ZERO, ensure_decimal, quantize_cents

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


class StateTaxMode(enum.StrEnum):
    NONE = "none"
    FLAT = "flat"
    PROGRESSIVE = "progressive"


@dataclass(frozen=True)
class StateBracket:
    up_to: Decimal | None
    rate: Decimal


@dataclass(frozen=True)
class StateTaxProfile:
    code: str
    name: str
    mode: StateTaxMode
    medicaid_expansion: bool = True
    hsa_conforming: bool = True
    exempts_social_security: bool = True
    exempts_us_treasury_interest: bool = True
    exempts_retirement_distributions: bool = False
    early_penalty_rate: Decimal = ZERO
    flat_rate: Decimal = ZERO
    standard_deductions: dict[FilingStatus, Decimal] | None = None
    brackets: dict[FilingStatus, tuple[StateBracket, ...]] | None = None
    surtax_threshold: Decimal | None = None
    surtax_rate: Decimal = ZERO
    ltcg_excise_threshold: Decimal | None = None
    ltcg_excise_rate: Decimal = ZERO

    def standard_deduction_for(self, status: FilingStatus) -> Decimal:
        if not self.standard_deductions:
            return ZERO
        if status in self.standard_deductions:
            return self.standard_deductions[status]
        return self.standard_deductions.get(FilingStatus.SINGLE, ZERO)

    def brackets_for(self, status: FilingStatus) -> tuple[StateBracket, ...]:
        if not self.brackets:
            return ()
        if status in self.brackets:
            return self.brackets[status]
        if status is FilingStatus.HOH and FilingStatus.SINGLE in self.brackets:
            return self.brackets[FilingStatus.SINGLE]
        return self.brackets.get(FilingStatus.SINGLE, ())


@dataclass(frozen=True)
class StateTaxComputation:
    state_code: str
    state_treasury_exempt_interest: Decimal
    state_agi: Decimal
    state_deduction_used: Decimal
    state_used_itemized: bool
    state_taxable_income: Decimal
    state_regular_tax: Decimal
    state_surtax: Decimal
    state_hsa_tax_drag: Decimal
    state_early_penalty: Decimal
    state_total_tax: Decimal
    state_marginal_rate: Decimal
    taxable_social_security_state: Decimal


def _parse_state_brackets(raw: list[dict[str, Any]]) -> tuple[StateBracket, ...]:
    out: list[StateBracket] = []
    for item in raw:
        up_to_raw = item.get("up_to")
        up_to = None if up_to_raw is None else ensure_decimal(up_to_raw, field_name="up_to")
        rate = ensure_decimal(item["rate"], field_name="rate")
        out.append(StateBracket(up_to=up_to, rate=rate))
    return tuple(out)


@lru_cache(maxsize=4)
def load_state_tax_profiles(path: Path | None = None) -> dict[str, StateTaxProfile]:
    """Load all US state tax profiles from YAML."""
    yaml_path = path or (DATA_DIR / "state_taxes.yaml")
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    profiles: dict[str, StateTaxProfile] = {}
    for code, entry in raw["states"].items():
        std_raw = entry.get("standard_deduction")
        std_map: dict[FilingStatus, Decimal] | None = None
        if isinstance(std_raw, dict):
            std_map = {
                FilingStatus(k): ensure_decimal(v, field_name=f"{code}.standard_deduction.{k}")
                for k, v in std_raw.items()
            }
        brk_raw = entry.get("brackets")
        brk_map: dict[FilingStatus, tuple[StateBracket, ...]] | None = None
        if isinstance(brk_raw, dict):
            brk_map = {FilingStatus(k): _parse_state_brackets(v) for k, v in brk_raw.items()}
        profiles[code.upper()] = StateTaxProfile(
            code=code.upper(),
            name=str(entry["name"]),
            mode=StateTaxMode(entry["mode"]),
            medicaid_expansion=bool(entry.get("medicaid_expansion", True)),
            hsa_conforming=bool(entry.get("hsa_conforming", True)),
            exempts_social_security=bool(entry.get("exempts_social_security", True)),
            exempts_us_treasury_interest=bool(entry.get("exempts_us_treasury_interest", True)),
            exempts_retirement_distributions=bool(
                entry.get("exempts_retirement_distributions", False)
            ),
            early_penalty_rate=ensure_decimal(entry.get("early_penalty_rate", "0")),
            flat_rate=ensure_decimal(entry.get("flat_rate", "0")),
            standard_deductions=std_map,
            brackets=brk_map,
            surtax_threshold=(
                None
                if entry.get("surtax_threshold") is None
                else ensure_decimal(entry["surtax_threshold"])
            ),
            surtax_rate=ensure_decimal(entry.get("surtax_rate", "0")),
            ltcg_excise_threshold=(
                None
                if entry.get("ltcg_excise_threshold") is None
                else ensure_decimal(entry["ltcg_excise_threshold"])
            ),
            ltcg_excise_rate=ensure_decimal(entry.get("ltcg_excise_rate", "0")),
        )
    return profiles


def get_state_profile(state_code: str) -> StateTaxProfile:
    """Return the `StateTaxProfile` for a 2-letter US state code (defaults to no-tax fallback)."""
    code = state_code.strip().upper()
    profiles = load_state_tax_profiles()
    if code in profiles:
        return profiles[code]
    return StateTaxProfile(code=code, name=code, mode=StateTaxMode.NONE)


def list_supported_states() -> list[tuple[str, str]]:
    """Return sorted `(code, name)` pairs for UI dropdowns and validation."""
    profiles = load_state_tax_profiles()
    return sorted((p.code, p.name) for p in profiles.values())


def _progressive_state_tax(
    taxable: Decimal,
    brackets: tuple[StateBracket, ...],
    inflation_factor: Decimal,
) -> tuple[Decimal, Decimal]:
    if taxable <= ZERO or not brackets:
        return ZERO, brackets[0].rate if brackets else ZERO
    tax = ZERO
    prev_cap = ZERO
    marginal = brackets[0].rate
    for b in brackets:
        marginal = b.rate
        if b.up_to is None:
            tax += (taxable - prev_cap) * b.rate
            break
        cap = quantize_cents(b.up_to * inflation_factor)
        if taxable <= cap:
            tax += (taxable - prev_cap) * b.rate
            break
        tax += (cap - prev_cap) * b.rate
        prev_cap = cap
    return quantize_cents(tax), marginal


def compute_generic_state_tax(
    *,
    state_code: str,
    filing_status: FilingStatus,
    fed_agi: Decimal,
    taxable_ss_fed: Decimal,
    treasury_interest_total: Decimal,
    net_ltcg: Decimal,
    muni_interest: Decimal,
    state_exempt_muni_pct: Decimal,
    hsa_nonconforming_income: Decimal,
    hsa_nonqual_income: Decimal,
    retirement_distributions_exemptable: Decimal,
    penalty_base: Decimal,
    inflation_factor: Decimal,
    custom_effective_rate: Decimal | None = None,
    local_tax_rate: Decimal = ZERO,
) -> StateTaxComputation:
    """Compute state + optional local income tax for any non-CA US state (or custom rate)."""
    profile = get_state_profile(state_code)
    inf = max(ONE, ensure_decimal(inflation_factor))
    local_rate = max(ZERO, ensure_decimal(local_tax_rate))

    treasury_exempt = (
        quantize_cents(max(ZERO, treasury_interest_total))
        if profile.exempts_us_treasury_interest
        else ZERO
    )
    taxable_ss_state = ZERO if profile.exempts_social_security else quantize_cents(taxable_ss_fed)
    ss_subtraction = quantize_cents(taxable_ss_fed - taxable_ss_state)
    ret_subtraction = (
        quantize_cents(max(ZERO, retirement_distributions_exemptable))
        if profile.exempts_retirement_distributions
        else ZERO
    )
    muni_addback = quantize_cents(
        max(ZERO, muni_interest) * (ONE - min(ONE, max(ZERO, state_exempt_muni_pct)))
    )
    hsa_addback = ZERO if profile.hsa_conforming else max(ZERO, hsa_nonconforming_income)
    hsa_dist_sub = ZERO if profile.hsa_conforming else max(ZERO, hsa_nonqual_income)

    state_agi_no_hsa = max(
        ZERO,
        quantize_cents(
            fed_agi
            - ss_subtraction
            - treasury_exempt
            - ret_subtraction
            - hsa_dist_sub
            + muni_addback
        ),
    )
    state_agi = quantize_cents(state_agi_no_hsa + hsa_addback)

    # Custom flat effective-rate override
    if custom_effective_rate is not None:
        eff = max(ZERO, ensure_decimal(custom_effective_rate))
        combined_rate = eff + local_rate
        regular = quantize_cents(state_agi * combined_rate)
        regular_no_hsa = quantize_cents(state_agi_no_hsa * combined_rate)
        hsa_drag = quantize_cents(max(ZERO, regular - regular_no_hsa))
        return StateTaxComputation(
            state_code=profile.code,
            state_treasury_exempt_interest=treasury_exempt,
            state_agi=state_agi,
            state_deduction_used=ZERO,
            state_used_itemized=False,
            state_taxable_income=state_agi,
            state_regular_tax=regular,
            state_surtax=ZERO,
            state_hsa_tax_drag=hsa_drag,
            state_early_penalty=ZERO,
            state_total_tax=regular,
            state_marginal_rate=combined_rate,
            taxable_social_security_state=taxable_ss_state,
        )

    # No-income-tax states (with optional WA LTCG excise tax)
    if profile.mode is StateTaxMode.NONE:
        surtax = ZERO
        marginal = ZERO
        if profile.ltcg_excise_threshold is not None and profile.ltcg_excise_rate > ZERO:
            thresh = quantize_cents(profile.ltcg_excise_threshold * inf)
            excess_ltcg = max(ZERO, net_ltcg - thresh)
            if excess_ltcg > ZERO:
                surtax = quantize_cents(excess_ltcg * profile.ltcg_excise_rate)
                marginal = profile.ltcg_excise_rate
        local_tax = quantize_cents(state_agi * local_rate) if local_rate > ZERO else ZERO
        total = quantize_cents(surtax + local_tax)
        return StateTaxComputation(
            state_code=profile.code,
            state_treasury_exempt_interest=treasury_exempt,
            state_agi=ZERO if local_rate == ZERO else state_agi,
            state_deduction_used=ZERO,
            state_used_itemized=False,
            state_taxable_income=ZERO,
            state_regular_tax=local_tax,
            state_surtax=surtax,
            state_hsa_tax_drag=ZERO,
            state_early_penalty=ZERO,
            state_total_tax=total,
            state_marginal_rate=marginal + local_rate,
            taxable_social_security_state=ZERO,
        )

    std_ded = quantize_cents(profile.standard_deduction_for(filing_status) * inf)

    def _calc_for_agi(agi_val: Decimal) -> tuple[Decimal, Decimal, Decimal, Decimal]:
        taxable = max(ZERO, quantize_cents(agi_val - std_ded))
        if profile.mode is StateTaxMode.FLAT:
            reg = quantize_cents(taxable * profile.flat_rate)
            marg = profile.flat_rate
        else:
            reg, marg = _progressive_state_tax(taxable, profile.brackets_for(filing_status), inf)
        sur = ZERO
        if profile.surtax_threshold is not None and profile.surtax_rate > ZERO:
            sur_thresh = quantize_cents(profile.surtax_threshold * inf)
            if taxable > sur_thresh:
                sur = quantize_cents((taxable - sur_thresh) * profile.surtax_rate)
                marg = marg + profile.surtax_rate
        if local_rate > ZERO:
            reg = quantize_cents(reg + taxable * local_rate)
            marg = marg + local_rate
        return taxable, reg, sur, marg

    taxable, regular, surtax, marginal = _calc_for_agi(state_agi)
    if hsa_addback > ZERO:
        _, reg_no_hsa, sur_no_hsa, _ = _calc_for_agi(state_agi_no_hsa)
        hsa_drag = quantize_cents(max(ZERO, (regular + surtax) - (reg_no_hsa + sur_no_hsa)))
    else:
        hsa_drag = ZERO

    early_pen = quantize_cents(max(ZERO, penalty_base) * profile.early_penalty_rate)
    total_tax = quantize_cents(regular + surtax + early_pen)

    return StateTaxComputation(
        state_code=profile.code,
        state_treasury_exempt_interest=treasury_exempt,
        state_agi=state_agi,
        state_deduction_used=std_ded,
        state_used_itemized=False,
        state_taxable_income=taxable,
        state_regular_tax=regular,
        state_surtax=surtax,
        state_hsa_tax_drag=hsa_drag,
        state_early_penalty=early_pen,
        state_total_tax=total_tax,
        state_marginal_rate=marginal,
        taxable_social_security_state=taxable_ss_state,
    )
