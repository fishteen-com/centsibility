"""Tests for the multi-state tax engine, generic ACA rules, and SQLite v2 migrations."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from centsibility.config import (
    AcaCoveredCaConfig,
    AcaOopConfig,
    FilingStatus,
    HouseholdConfig,
    HouseholdMemberConfig,
    SocialSecurityConfig,
)
from centsibility.domain.aca_covered_ca import compute_aca_subsidy
from centsibility.domain.state_taxes import (
    StateTaxMode,
    get_state_profile,
    list_supported_states,
)
from centsibility.domain.taxes_us_ca import TaxInput, calculate_taxes
from centsibility.money import ZERO
from centsibility.storage.db import CentsibilityStore


def _base_tax_input(**overrides: Any) -> TaxInput:
    defaults: dict[str, Any] = dict(
        tax_year=2026,
        filing_status=FilingStatus.MFJ,
        ordinary_income=Decimal("120000.00"),
        long_term_capital_gains=Decimal("30000.00"),
        gross_social_security=Decimal("40000.00"),
        us_treasury_direct_interest=Decimal("5000.00"),
        hsa_ca_taxable_income=Decimal("2000.00"),
        early_traditional_withdrawal_unexempt=Decimal("10000.00"),
    )
    defaults.update(overrides)
    return TaxInput(**defaults)


def test_all_50_states_plus_dc_loaded() -> None:
    states = list_supported_states()
    codes = {code for code, _ in states}
    assert len(codes) == 51
    for code in ("CA", "TX", "FL", "WA", "NY", "NJ", "IL", "PA", "MA", "OR", "VA", "DC"):
        assert code in codes


def test_no_tax_states_pay_zero_state_tax_and_zero_hsa_drag() -> None:
    for code in ("TX", "FL", "NV", "WY", "AK", "SD", "TN", "NH"):
        res = calculate_taxes(_base_tax_input(state_code=code))
        assert res.state_code == code
        assert res.state_total_tax == ZERO
        assert res.state_hsa_tax_drag == ZERO
        assert res.state_early_penalty == ZERO
        assert res.federal_total_tax > ZERO


def test_washington_ltcg_excise_tax_above_threshold() -> None:
    below = calculate_taxes(
        _base_tax_input(
            state_code="WA",
            ordinary_income=Decimal("100000.00"),
            long_term_capital_gains=Decimal("200000.00"),
        )
    )
    assert below.state_total_tax == ZERO

    above = calculate_taxes(
        _base_tax_input(
            state_code="WA",
            ordinary_income=Decimal("100000.00"),
            long_term_capital_gains=Decimal("370000.00"),
        )
    )
    # 7% on ($370k - $270k) = $7,000
    assert above.state_total_tax == Decimal("7000.00")


def test_flat_tax_state_and_retirement_exemption_illinois() -> None:
    # Illinois exempts retirement distributions (401k/IRA/pension), SS, and US Treasury interest
    res = calculate_taxes(
        _base_tax_input(
            state_code="IL",
            ordinary_income=Decimal("80000.00"),
            long_term_capital_gains=ZERO,
            retirement_distributions_exemptable=Decimal("80000.00"),
            gross_social_security=Decimal("40000.00"),
            us_treasury_direct_interest=Decimal("5000.00"),
            hsa_ca_taxable_income=Decimal("2000.00"),
            early_traditional_withdrawal_unexempt=ZERO,
        )
    )
    assert res.state_total_tax == ZERO
    assert res.state_hsa_tax_drag == ZERO


def test_progressive_states_ny_nj_and_local_tax() -> None:
    # NJ does NOT conform to Federal HSA; NY does conform
    ny = calculate_taxes(_base_tax_input(state_code="NY"))
    nj = calculate_taxes(_base_tax_input(state_code="NJ"))
    assert ny.state_total_tax > ZERO
    assert ny.state_hsa_tax_drag == ZERO
    assert nj.state_total_tax > ZERO
    assert nj.state_hsa_tax_drag > ZERO

    # Local tax (e.g., NYC ~3.876%) increases NY state+local tax
    nyc = calculate_taxes(_base_tax_input(state_code="NY", local_tax_rate=Decimal("0.03876")))
    assert nyc.state_total_tax > ny.state_total_tax


def test_custom_state_effective_rate_override() -> None:
    res = calculate_taxes(
        _base_tax_input(
            state_code="CO",
            ordinary_income=Decimal("100000.00"),
            long_term_capital_gains=ZERO,
            gross_social_security=ZERO,
            us_treasury_direct_interest=ZERO,
            hsa_ca_taxable_income=ZERO,
            early_traditional_withdrawal_unexempt=ZERO,
            custom_state_effective_rate=Decimal("0.05"),
        )
    )
    assert res.state_total_tax == Decimal("5000.00")


def test_aca_medicaid_expansion_vs_non_expansion_states() -> None:
    cfg = AcaCoveredCaConfig(
        enabled=True,
        benchmark_silver_monthly_age40_usd=Decimal("550.00"),
        estimated_oop_by_csr_tier_usd=AcaOopConfig(
            csr_94=Decimal("1200.00"),
            csr_87=Decimal("2800.00"),
            csr_73=Decimal("5400.00"),
            silver_standard=Decimal("8200.00"),
        ),
    )
    # 120% FPL for 2-person household (~$25,380)
    ca_res = compute_aca_subsidy(
        aca_magi=Decimal("25000.00"),
        household_size=2,
        member_ages=[55, 53],
        config=cfg,
        state_code="CA",
    )
    assert ca_res.medicaid_eligible is True
    assert ca_res.net_premium_annual_usd == ZERO

    # In TX (non-expansion), 120% FPL gets ACA subsidies (not Medicaid!)
    tx_res = compute_aca_subsidy(
        aca_magi=Decimal("25000.00"),
        household_size=2,
        member_ages=[55, 53],
        config=cfg,
        state_code="TX",
    )
    assert tx_res.medicaid_eligible is False
    assert tx_res.premium_tax_credit_annual_usd > ZERO

    # In TX, 80% FPL falls in coverage gap (no PTC, no Medicaid)
    tx_gap = compute_aca_subsidy(
        aca_magi=Decimal("16000.00"),
        household_size=2,
        member_ages=[55, 53],
        config=cfg,
        state_code="TX",
    )
    assert tx_gap.medicaid_eligible is False
    assert tx_gap.premium_tax_credit_annual_usd == ZERO
    assert tx_gap.net_premium_annual_usd == tx_gap.benchmark_slcsp_annual_usd


def test_sqlite_v2_migrations_and_auth_store(tmp_path: Path) -> None:
    store = CentsibilityStore(tmp_path / "test_v2.db")
    store.init_db()
    assert store.get_auth_value("ui_passphrase_hash") is None
    store.set_auth_value("ui_passphrase_hash", "$argon2id$test")
    assert store.get_auth_value("ui_passphrase_hash") == "$argon2id$test"

    # Re-running init_db is idempotent
    store.init_db()
    assert store.get_auth_value("ui_passphrase_hash") == "$argon2id$test"


def test_household_config_supports_any_state_and_local_tax() -> None:
    hh = HouseholdConfig(
        filing_status=FilingStatus.SINGLE,
        state="TX",
        household_size=1,
        local_tax_rate=Decimal("0.01"),
        members=[
            HouseholdMemberConfig(
                id="primary",
                birth_date=date(1985, 1, 1),
                retirement_date=date(2035, 1, 1),
                social_security=SocialSecurityConfig(
                    claiming_age=67,
                    pia_monthly_usd=Decimal("2500.00"),
                ),
            )
        ],
    )
    assert hh.state == "TX"
    assert get_state_profile(hh.state).mode is StateTaxMode.NONE
