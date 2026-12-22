"""Tests for the modular YAML-driven brokerage CSV format registry and auto-detection."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from centsibility.config import BrokerageFormat, TaxBucket
from centsibility.ingestion.brokerage_csv import LotParseError, parse_brokerage_csv
from centsibility.ingestion.brokerage_registry import (
    detect_brokerage_format,
    get_brokerage_spec,
    list_brokerage_formats,
    load_brokerage_registry,
)
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import UiAccount
from tests._helpers import make_authenticated_client


def test_builtin_yaml_registry_loads_all_formats() -> None:
    formats = list_brokerage_formats()
    ids = [f.id for f in formats]
    assert len(formats) >= 10
    for expected in (
        "fidelity",
        "vanguard",
        "schwab",
        "etrade",
        "ibkr",
        "merrill",
        "morgan_stanley",
        "robinhood",
        "wealthfront",
        "canonical",
    ):
        assert expected in ids
        spec = get_brokerage_spec(expected)
        assert spec.label
        assert spec.acquired_cols and spec.quantity_cols and spec.basis_cols

    # Backward compatibility with BrokerageFormat enum
    assert get_brokerage_spec(BrokerageFormat.FIDELITY).id == "fidelity"


def test_parse_expanded_brokerages_and_auto_detect() -> None:
    today = date(2026, 11, 30)

    # E*TRADE
    etrade_csv = (
        "Symbol,Date Acquired,Quantity,Price Paid,Total Cost,Market Value\n"
        'VTI,03/15/2021,100.00,$200.00,"$20,000.00","$28,500.00"\n'
    )
    res_et = parse_brokerage_csv(etrade_csv, "auto", today=today)
    assert res_et.detected_format in {"etrade", "fidelity", "vanguard"}
    assert len(res_et.lots) == 1
    assert res_et.lots[0].symbol == "VTI"
    assert res_et.lots[0].acquired_on == date(2021, 3, 15)
    assert res_et.lots[0].cost_basis_total == Decimal("20000.00")

    # Interactive Brokers (IBKR) with compact YYYYMMDD dates
    ibkr_csv = (
        "Symbol,OpenDateTime,Quantity,Cost Basis Money,Position Value\n"
        "VXUS,20220410,250,14500.00,16250.00\n"
    )
    detected_ibkr = detect_brokerage_format(ibkr_csv)
    assert detected_ibkr is not None and detected_ibkr.id == "ibkr"
    res_ibkr = parse_brokerage_csv(ibkr_csv, "auto", today=today)
    assert res_ibkr.detected_format == "ibkr"
    assert res_ibkr.lots[0].acquired_on == date(2022, 4, 10)
    assert res_ibkr.lots[0].quantity == Decimal("250")
    assert res_ibkr.lots[0].cost_basis_total == Decimal("14500.00")

    # Morgan Stanley / Shareworks (Vest Date)
    ms_csv = (
        "Security Symbol,Vest Date,Vested Shares,Total Cost Basis,Market Value\n"
        'GOOG,05/25/2023,40,"$4,800.00","$7,200.00"\n'
    )
    res_ms = parse_brokerage_csv(ms_csv, "auto", today=today)
    assert res_ms.detected_format == "morgan_stanley"
    assert res_ms.lots[0].symbol == "GOOG"
    assert res_ms.lots[0].quantity == Decimal("40")
    assert res_ms.lots[0].cost_basis_total == Decimal("4800.00")

    # Unknown format raises LotParseError
    with pytest.raises(LotParseError):
        parse_brokerage_csv(etrade_csv, "nonexistent_broker", today=today)


def test_custom_user_yaml_override_adds_new_brokerage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_yaml = tmp_path / "custom_brokers.yaml"
    custom_yaml.write_text(
        """
formats:
  - id: acme_broker
    label: "Acme Community Broker"
    columns:
      symbol: ["asset_code"]
      acquired: ["bought_on"]
      quantity: ["units_held"]
      basis: ["original_cost_usd"]
      value: ["latest_val_usd"]
""",
        encoding="utf-8",
    )
    reg = load_brokerage_registry(extra_yaml_path=custom_yaml)
    assert "acme_broker" in reg
    assert reg["acme_broker"].label == "Acme Community Broker"

    csv_text = (
        "Asset_Code,Bought_On,Units_Held,Original_Cost_USD,Latest_Val_USD\n"
        "SCHD,2024-01-12,75,5625.00,6150.00\n"
    )
    monkeypatch.setenv("CENTSIBILITY_BROKERAGE_FORMATS_YAML", str(custom_yaml))
    res = parse_brokerage_csv(csv_text, "auto", today=date(2026, 11, 30))
    assert res.detected_format == "acme_broker"
    assert res.lots[0].symbol == "SCHD"
    assert res.lots[0].cost_basis_total == Decimal("5625.00")


def test_setup_lots_ui_renders_yaml_formats_and_auto_detects_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path, csrf = make_authenticated_client(
        monkeypatch, tmp_path, csrf_path="/setup/lots"
    )
    store = CentsibilityStore(db_path=db_path)
    store.upsert_account(
        UiAccount(
            id="acct_taxable",
            name="Main Taxable",
            owner_id="primary",
            tax_bucket=TaxBucket.TAXABLE_BROKERAGE,
            balance_usd=Decimal("0.00"),
            asset_class_weights={"us_equity": Decimal("1.0")},
        )
    )

    page = client.get("/setup/lots")
    assert page.status_code == 200
    assert "Auto-Detect (Recommended)" in page.text
    assert "Interactive Brokers (IBKR)" in page.text
    assert "Morgan Stanley / Shareworks" in page.text
    assert "E*TRADE" in page.text

    # Upload an IBKR CSV using Auto-Detect
    ibkr_csv = (
        "Symbol,OpenDateTime,Quantity,Cost Basis Money,Position Value\n"
        "VTI,20230615,50,11000.00,13500.00\n"
    )
    prev = client.post(
        "/setup/lots/import/preview",
        data={
            "csrf_token": csrf,
            "account_id": "acct_taxable",
            "import_source": "csv",
            "brokerage_format": "auto",
        },
        files={"csv_file": ("ibkr.csv", ibkr_csv.encode("utf-8"), "text/csv")},
    )
    assert prev.status_code == 200
    assert "VTI" in prev.text
    assert "Import Preview" in prev.text or "Confirm" in prev.text
