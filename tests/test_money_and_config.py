"""Phase 1 unit tests for exact Decimal money helpers and strict config.yaml validation."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from centsibility.config import CentsibilityConfig, FilingStatus, load_config
from centsibility.money import (
    Money,
    cents_to_decimal,
    decimal_to_cents,
    ensure_decimal,
    parse_number,
    quantize_cents,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("$1,234.56", Decimal("1234.56")),
        ("+$67.41", Decimal("67.41")),
        ("-$12.34", Decimal("-12.34")),
        ("($5.00)", Decimal("-5.00")),
        ("4.791", Decimal("4.791")),
        ("+2.00%", Decimal("2.00")),
        (".50", Decimal("0.50")),
    ],
)
def test_parse_number_valid(raw: str, expected: Decimal) -> None:
    assert parse_number(raw) == expected


@pytest.mark.parametrize("raw", ["", "--", "abc", "$1,234.56.78", "1" * 21, "0." + "1" * 11])
def test_parse_number_rejects_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_number(raw)


def test_ensure_decimal_rejects_floats_and_bools() -> None:
    with pytest.raises(TypeError, match="IEEE-754 float"):
        ensure_decimal(12.34)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="bool"):
        ensure_decimal(True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite"):
        ensure_decimal(Decimal("NaN"))
    assert ensure_decimal("100.05") == Decimal("100.05")
    assert ensure_decimal(42) == Decimal("42")


def test_cents_conversions_and_rounding() -> None:
    assert cents_to_decimal(-12345) == Decimal("-123.45")
    assert decimal_to_cents(Decimal("123.455")) == 12346
    assert quantize_cents(Decimal("10.005")) == Decimal("10.01")
    with pytest.raises(TypeError):
        cents_to_decimal(12.5)  # type: ignore[arg-type]


def test_money_arithmetic_and_fx() -> None:
    a = Money(Decimal("100.25"), "USD")
    b = Money(Decimal("49.75"), "USD")
    assert (a + b) == Money(Decimal("150.00"), "USD")
    assert (a - b) == Money(Decimal("50.50"), "USD")
    assert (-a) == Money(Decimal("-100.25"), "USD")
    assert (a * 2) == Money(Decimal("200.50"), "USD")

    eur = Money(Decimal("1000.00"), "EUR")
    assert eur.to_usd(Decimal("1.0825")) == Money(Decimal("1082.50"), "USD")
    with pytest.raises(ValueError, match="Currency mismatch"):
        _ = a + eur
    with pytest.raises(TypeError):
        Money(10.5, "USD")  # type: ignore[arg-type]


def test_config_example_loads_cleanly_as_mfj() -> None:
    example_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
    cfg = load_config(example_path)
    assert isinstance(cfg, CentsibilityConfig)
    assert cfg.household.filing_status is FilingStatus.MFJ
    assert cfg.actual_budget is not None
    assert cfg.actual_budget.currency == "USD"
    assert len(cfg.foreign_rental_properties) == 1
    assert cfg.foreign_rental_properties[0].depreciation_years_federal == 30
    assert cfg.foreign_rental_properties[0].depreciation_years_california == 40
    assert cfg.aca_covered_ca.enhanced_8_5_cap_enabled is False


def test_config_rejects_unquoted_yaml_float(tmp_path: Path) -> None:
    example_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
    data = yaml.safe_load(example_path.read_text(encoding="utf-8"))
    data["simulation_assumptions"]["cpi_annual"] = 0.025  # raw float!
    bad_path = tmp_path / "bad_config.yaml"
    bad_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValidationError, match="Floats are forbidden"):
        load_config(bad_path)


def test_config_rejects_wrong_federal_ads_years(tmp_path: Path) -> None:
    example_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
    data = yaml.safe_load(example_path.read_text(encoding="utf-8"))
    # Post-2017 foreign rental must be 30-year Federal ADS unless allow_custom_ads_years=True
    data["foreign_rental_properties"][0]["depreciation_years_federal"] = 40
    bad_path = tmp_path / "bad_ads.yaml"
    bad_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValidationError, match="must be 30 years"):
        load_config(bad_path)


def test_config_rejects_unknown_extra_keys(tmp_path: Path) -> None:
    example_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
    data = yaml.safe_load(example_path.read_text(encoding="utf-8"))
    data["unexpected_typo_field"] = True
    bad_path = tmp_path / "extra.yaml"
    bad_path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_config(bad_path)
