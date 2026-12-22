"""Unit tests for Fidelity, Vanguard, Schwab tax-lot CSVs, Fidelity paste, diff, and valuation."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from centsibility.config import BrokerageFormat
from centsibility.ingestion.brokerage_csv import (
    LotParseError,
    diff_lots,
    implied_prices_by_symbol,
    load_latest_brokerage_csv,
    lot_key,
    parse_brokerage_csv,
    parse_fidelity_paste,
    to_taxable_lot_states,
)
from centsibility.ingestion.valuation import one_year_after, term_for, value_lot
from scripts.generate_fixtures import FixtureManifest


def test_parse_synthetic_fidelity_vanguard_schwab_csvs(synthetic_env: FixtureManifest) -> None:
    today = date(2026, 11, 1)

    _, fid = load_latest_brokerage_csv(
        synthetic_env.brokerage_dir, "fidelity_lots_*.csv", BrokerageFormat.FIDELITY, today=today
    )
    assert len(fid.lots) == 4
    assert fid.lots[0].symbol == "VTI"
    assert fid.lots[0].cost_basis_total == Decimal("60480.00")
    assert fid.lots[1].acquired_on == date(2024, 2, 29)  # leap-year lot preserved

    _, van = load_latest_brokerage_csv(
        synthetic_env.brokerage_dir, "vanguard_lots_*.csv", BrokerageFormat.VANGUARD, today=today
    )
    assert len(van.lots) == 3
    assert van.lots[1].symbol == "BND"
    assert van.lots[1].cost_basis_total == Decimal("59500.00")

    _, sch = load_latest_brokerage_csv(
        synthetic_env.brokerage_dir, "schwab_lots_*.csv", BrokerageFormat.SCHWAB, today=today
    )
    assert len(sch.lots) == 3
    assert sch.lots[0].symbol == "SCHB"
    assert sch.lots[1].symbol == "SGOV"

    all_lots = fid.lots + van.lots + sch.lots
    implied = implied_prices_by_symbol(all_lots)
    assert implied["VTI"] == Decimal("290.0000")
    states = to_taxable_lot_states(all_lots, prices=implied)
    assert len(states) == 10
    assert all(s.market_value > Decimal("0") for s in states)


def test_fidelity_web_paste_parser_and_multiset_diff() -> None:
    paste = (
        "Acquired\tQuantity\tCost basis total\tAverage cost basis\tCurrent value\n"
        "Mar-15-2020\t100.000\t$15,000.00\t$150.00\t$29,000.00\n"
        "Jun-01-2025\t50.000\t$13,500.00\t$270.00\t$14,500.00\n"
        "Total\t150.000\t$28,500.00\t--\t$43,500.00\n"
    )
    res = parse_fidelity_paste(paste, symbol="VTI", today=date(2026, 11, 1))
    assert len(res.lots) == 2
    assert len(res.ignored_lines) == 1  # Totals row ignored cleanly

    old_keys = [lot_key(x.symbol, x.acquired_on, x.quantity, x.cost_basis_total) for x in res.lots]
    new_keys = [
        old_keys[0],
        lot_key("VTI", date(2026, 1, 15), Decimal("25.000"), Decimal("7100.00")),
    ]
    d = diff_lots(old_keys, new_keys)
    assert len(d.unchanged) == 1
    assert len(d.removed) == 1
    assert len(d.added) == 1


def test_malformed_csv_rejects_whole_file_with_row_error() -> None:
    bad_csv = (
        "Symbol,Acquired,Quantity,Cost Basis Total\n"
        "VTI,Mar-15-2020,-50,$10,000.00\n"
        "VTI,Jan-01-2099,10,$3,000.00\n"
    )
    with pytest.raises(LotParseError) as exc_info:
        parse_brokerage_csv(bad_csv, BrokerageFormat.FIDELITY, today=date(2026, 11, 1))
    assert any("Row 2" in err and "quantity" in err for err in exc_info.value.errors)
    assert any("Row 3" in err and "future" in err for err in exc_info.value.errors)


def test_valuation_leap_year_holding_period_and_gain() -> None:
    # Acquired Feb 29, 2024 -> 1-year anniversary is Feb 28, 2025
    acq = date(2024, 2, 29)
    assert one_year_after(acq) == date(2025, 2, 28)
    assert term_for(acq, date(2025, 2, 28)) == "short"  # Exactly 1 year is still short-term
    assert term_for(acq, date(2025, 3, 1)) == "long"  # > 1 year is long-term

    val = value_lot(Decimal("100"), Decimal("20000.00"), Decimal("250.00"))
    assert val.market_value == Decimal("25000.00")
    assert val.unrealized_gain == Decimal("5000.00")
    assert val.gain_pct == Decimal("25.00")


def test_fidelity_per_position_tax_lots_csv_auto_detects_banner_symbol() -> None:
    csv_text = (
        "ACME (ACME CORP INC)\n"
        "Z00000001 (Joint WROS - TOD)\n"
        "\n"
        '"Acquired","Term","$ Total gain/loss","% Total gain/loss","Current value",'
        '"Quantity","Average cost basis","Cost basis total","Sale avail. date",'
        '"Transfer avail. date","Share source","Grant date"\n'
        '"Mar-15-2022","Long","+$5,000.00","+50.00%","$15,000.00","100.000",'
        '"$100.00","$10,000.00","--","--","RSU","Mar-15-2020"\n'
        '"Jun-01-2026","Short","+$500.00","+10.00%","$5,500.00","36.667",'
        '"$136.36","$5,000.00","--","--","Open Market","--"\n'
    )
    res = parse_brokerage_csv(csv_text, BrokerageFormat.FIDELITY, today=date(2026, 11, 27))
    assert res.detected_symbol == "ACME"
    assert len(res.lots) == 2
    assert res.lots[0].symbol == "ACME"
    assert res.lots[0].acquired_on == date(2022, 3, 15)
    assert res.lots[0].quantity == Decimal("100.000")
    assert res.lots[0].cost_basis_total == Decimal("10000.00")
    assert res.lots[0].current_value == Decimal("15000.00")
    assert res.lots[1].symbol == "ACME"
    assert res.lots[1].quantity == Decimal("36.667")


def test_schwab_per_position_lot_details_csv_auto_detects_banner_symbol() -> None:
    csv_text = (
        '"GOOG Lot Details for  ...748 as of 04:41 AM ET, 11/27/2026","","","","","","","",""\n'
        '"","","","","","","","",""\n'
        '"Open Date","Quantity","Price","Cost/Share","Market Value","Cost Basis",'
        '"Gain/Loss ($)","Gain/Loss (%)","Holding Period"\n'
        '"04/12/2021","100","$175.50","$112.30","$17,550.00","$11,230.00",'
        '"+$6,320.00","+56.28%","Long Term"\n'
        '"06/15/2026","25.5","$175.50","$160.00","$4,475.25","$4,080.00",'
        '"+$395.25","+9.69%","Short Term"\n'
        '"Total","125.5","$175.50","$121.99","$22,025.25","$15,310.00",'
        '"+$6,715.25","+43.86%",""\n'
    )
    res = parse_brokerage_csv(csv_text, BrokerageFormat.SCHWAB, today=date(2026, 11, 27))
    assert res.detected_symbol == "GOOG"
    assert len(res.lots) == 2
    assert len(res.ignored_lines) == 1  # Total row ignored cleanly
    assert res.lots[0].symbol == "GOOG"
    assert res.lots[0].acquired_on == date(2021, 4, 12)
    assert res.lots[0].quantity == Decimal("100")
    assert res.lots[0].cost_basis_total == Decimal("11230.00")
    assert res.lots[0].current_value == Decimal("17550.00")
    assert res.lots[1].symbol == "GOOG"
    assert res.lots[1].quantity == Decimal("25.5")

    # Also handles dotted tickers (BRK.B) and missing leading quote on banner line
    unquoted_banner_csv = (
        'BRK.B Lot Details for Individual ...123 as of 04:41 AM ET, '
        '11/27/2026","","","","","","",""\n'
        '"","","","","","","","",""\n'
        '"Open Date","Quantity","Price","Cost/Share","Market Value","Cost Basis",'
        '"Gain/Loss ($)","Gain/Loss (%)","Holding Period"\n'
        '"01/15/2023","10","$450.00","$310.00","$4,500.00","$3,100.00",'
        '"+$1,400.00","+45.16%","Long Term"\n'
    )
    res_brk = parse_brokerage_csv(
        unquoted_banner_csv, BrokerageFormat.SCHWAB, today=date(2026, 11, 27)
    )
    assert res_brk.detected_symbol == "BRK.B"
    assert len(res_brk.lots) == 1
    assert res_brk.lots[0].symbol == "BRK.B"
