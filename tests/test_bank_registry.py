"""Tests for the modular YAML-driven bank & credit-card CSV format registry."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from centsibility.domain.expenses.models import AccountKind
from centsibility.ingestion.bank_csv import BankCsvParseError, parse_bank_csv
from centsibility.ingestion.bank_registry import (
    detect_bank_yaml_format,
    list_bank_yaml_formats,
    load_bank_yaml_registry,
)
from tests._helpers import make_authenticated_client


def test_builtin_bank_yaml_registry_loads_formats() -> None:
    formats = list_bank_yaml_formats()
    ids = [f.id for f in formats]
    for expected in ("ally", "us_bank", "schwab_bank", "fidelity_card", "mercury", "sofi"):
        assert expected in ids


def test_auto_detect_and_parse_yaml_bank_formats() -> None:
    # Ally Bank Checking
    ally_csv = (
        "Date,Time,Amount,Type,Description\n"
        "2026-03-10,08:15:00,-125.50,Withdrawal,TRADER JOES #100\n"
        "2026-03-15,09:00:00,3200.00,Deposit,PAYROLL DIRECT DEP\n"
    )
    detected = detect_bank_yaml_format(["Date", "Time", "Amount", "Type", "Description"])
    assert detected is not None and detected.id == "ally"

    res = parse_bank_csv(ally_csv)
    assert len(res.transactions) == 2
    assert res.transactions[0].source_bank == "ally"
    assert res.transactions[0].account_kind is AccountKind.BANK
    assert res.transactions[0].tx_date == date(2026, 3, 10)
    assert res.transactions[0].withdrawals_usd == Decimal("125.50")
    assert res.transactions[1].deposits_usd == Decimal("3200.00")

    # Schwab Bank Checking (separate Withdrawal / Deposit columns)
    schwab_csv = (
        "Date,Status,Type,CheckNumber,Description,Withdrawal,Deposit\n"
        "04/02/2026,Posted,ACH,,WHOLE FOODS,$84.20,\n"
        "04/05/2026,Posted,ACH,,EMPLOYER PAYROLL,,$4500.00\n"
    )
    res_sw = parse_bank_csv(schwab_csv, fmt="schwab_bank")
    assert len(res_sw.transactions) == 2
    assert res_sw.transactions[0].source_bank == "schwab_bank"
    assert res_sw.transactions[0].withdrawals_usd == Decimal("84.20")
    assert res_sw.transactions[1].deposits_usd == Decimal("4500.00")

    with pytest.raises(BankCsvParseError):
        parse_bank_csv(ally_csv, fmt="nonexistent_bank_fmt")


def test_custom_user_bank_yaml_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_yaml = tmp_path / "custom_banks.yaml"
    custom_yaml.write_text(
        """
formats:
  - id: acme_cu
    label: "Acme Credit Union"
    source_bank: "acme_cu"
    account_kind: "bank"
    default_account: "Acme Checking"
    required_headers: ["posted_on", "merchant_text", "signed_usd"]
    date_col: "posted_on"
    description_col: "merchant_text"
    amount_col: "signed_usd"
    positive_is_spend: true
""",
        encoding="utf-8",
    )
    reg = load_bank_yaml_registry(extra_yaml_path=custom_yaml)
    assert "acme_cu" in reg

    csv_text = (
        "Posted_On,Merchant_Text,Signed_USD\n"
        "2026-05-01,COFFEE ROASTERS,6.75\n"
    )
    monkeypatch.setenv("CENTSIBILITY_BANK_FORMATS_YAML", str(custom_yaml))
    res = parse_bank_csv(csv_text)
    assert res.transactions[0].source_bank == "acme_cu"
    assert res.transactions[0].withdrawals_usd == Decimal("6.75")


def test_expenses_import_ui_lists_yaml_bank_formats(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, _, _ = make_authenticated_client(
        monkeypatch, tmp_path, csrf_path="/expenses/import"
    )
    resp = client.get("/expenses/import")
    assert resp.status_code == 200
    assert "Ally Bank Checking / Savings" in resp.text
    assert "Charles Schwab Bank Checking" in resp.text
    assert "Mercury Checking" in resp.text
