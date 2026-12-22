"""Unit tests for brokerage Positions CSV ingestion (Fidelity, Vanguard, Schwab)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from centsibility.ingestion.positions_csv import PositionParseError, parse_positions_csv


def test_fidelity_multi_account_positions_csv_with_filter_and_core_cash() -> None:
    csv_text = (
        "Account Number,Account Name,Symbol,Description,Quantity,Last Price,Current Value\n"
        "X11111111,Rollover IRA,FXAIX,FIDELITY 500 INDEX,1000,$200.00,$200000.00\n"
        "X11111111,Rollover IRA,SPAXX**,FIDELITY GOVT MONEY MARKET,,--,$12500.50\n"
        "X11111111,Rollover IRA,Pending Activity,,,,$0.00\n"
        "X22222222,Roth IRA,VTI,VANGUARD TOTAL STOCK,500,$280.00,$140000.00\n"
        "\n"
        '"The data and information in this spreadsheet is provided to you solely for your use."\n'
    )
    res = parse_positions_csv(csv_text, account_filter="Rollover IRA")
    by_sym = {p.symbol: p for p in res.positions}
    assert set(by_sym.keys()) == {"FXAIX", "SPAXX"}
    assert by_sym["FXAIX"].quantity == Decimal("1000")
    assert by_sym["FXAIX"].current_value_usd == Decimal("200000.00")
    assert by_sym["SPAXX"].quantity == Decimal("12500.50")
    assert by_sym["SPAXX"].current_price_usd == Decimal("1")
    assert by_sym["SPAXX"].current_value_usd == Decimal("12500.50")


def test_vanguard_and_schwab_positions_csv_and_duplicate_ticker_aggregation() -> None:
    vanguard_csv = (
        "Account Number,Investment Name,Symbol,Shares,Share Price,Total Value\n"
        "999001,Vanguard Total Stock,VTI,200,280.00,56000.00\n"
        "999001,Vanguard Total Stock,VTI,50,280.00,14000.00\n"
        "999001,Vanguard Federal Money Market,VMFXX,8000,1.00,8000.00\n"
    )
    v_res = parse_positions_csv(vanguard_csv)
    v_by = {p.symbol: p for p in v_res.positions}
    assert v_by["VTI"].quantity == Decimal("250")
    assert v_by["VTI"].current_value_usd == Decimal("70000.00")
    assert v_by["VMFXX"].current_value_usd == Decimal("8000.00")

    schwab_csv = (
        '"Positions for account Roth IRA as of 10/10/2026"\n'
        '"Symbol","Description","Quantity","Price","Market Value"\n'
        '"SCHD","SCHWAB US DIVIDEND","400","$80.00","$32,000.00"\n'
        '"Cash & Cash Investments","--","--","--","$4,500.00"\n'
        '"Account Total","--","--","--","$36,500.00"\n'
    )
    s_res = parse_positions_csv(schwab_csv)
    s_by = {p.symbol: p for p in s_res.positions}
    assert set(s_by.keys()) == {"SCHD", "CASH"}
    assert s_by["SCHD"].current_value_usd == Decimal("32000.00")
    assert s_by["CASH"].quantity == Decimal("4500.00")
    assert s_by["CASH"].current_value_usd == Decimal("4500.00")


def test_invalid_positions_csv_raises_clean_error() -> None:
    with pytest.raises(PositionParseError, match="header row"):
        parse_positions_csv("Foo,Bar\n1,2\n")
