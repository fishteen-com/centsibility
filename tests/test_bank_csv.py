"""Unit tests for Phase 8A bank & credit-card CSV parsers and same-day-safe deduplication."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from centsibility.ingestion.bank_csv import (
    BankCsvFormat,
    BankCsvParseError,
    GenericColumnMapping,
    detect_bank_csv_format,
    detect_csv_headers,
    parse_bank_csv,
)
from centsibility.storage.models import AccountKind, DepositEligibility, EligibilityStatus


def test_parse_sfcu_csv_and_same_day_identical_transactions() -> None:
    csv_text = (
        "Date,Account,Description,Deposits,Withdrawals\n"
        "01/15/2025,Checking,BLUE BOTTLE COFFEE,,$5.75\n"
        "01/15/2025,Checking,BLUE BOTTLE COFFEE,,$5.75\n"
        '01/16/2025,Checking,EMPLOYER PAYROLL,"$4,250.00",\n'
        '01/20/2025,Savings,TO CHECKING,,"$1,000.00"\n'
    )
    res = parse_bank_csv(csv_text)
    assert res.detected_format is BankCsvFormat.SFCU
    assert len(res.transactions) == 4

    c1, c2, payroll, xfer = res.transactions
    assert c1.tx_date == date(2025, 1, 15)
    assert c1.tax_year == 2025
    assert c1.source_bank == "sfcu"
    assert c1.account_kind is AccountKind.BANK
    assert c1.withdrawals_usd == Decimal("5.75")
    assert c1.deposits_usd == Decimal("0.00")
    # Same-day identical charges get distinct fingerprints so neither is dropped
    assert c1.import_fingerprint != c2.import_fingerprint

    # Re-parsing the same CSV produces identical fingerprints for safe deduplication
    res_again = parse_bank_csv(csv_text)
    assert [t.import_fingerprint for t in res_again.transactions] == [
        t.import_fingerprint for t in res.transactions
    ]

    assert payroll.deposits_usd == Decimal("4250.00")
    assert payroll.withdrawals_usd == Decimal("0.00")
    assert xfer.account_name == "Savings"
    assert xfer.withdrawals_usd == Decimal("1000.00")


def test_parse_sfcu_online_banking_export_with_debit_credit_status_and_check() -> None:
    csv_text = (
        "Account Number,Post Date,Check,Description,Debit,Credit,Status,Balance\n"
        '"******4242",11/25/2026,,"ACH Credit ACME CORP 0000 - PAYROLL ",,1500.00,Posted,12386.46\n'
        '"******4242",11/24/2026,1088,"CHECK PAID",275.50,,Posted,10886.46\n'
        '"******4242",11/26/2026,,"PENDING ATM HOLD",40.00,,Pending,12346.46\n'
    )
    res = parse_bank_csv(csv_text)
    assert res.detected_format is BankCsvFormat.SFCU
    assert res.skipped_pending_count == 1
    assert any("Pending" in w for w in res.warnings)
    assert len(res.transactions) == 2

    payroll, chk = res.transactions
    assert payroll.tx_date == date(2026, 11, 25)
    assert payroll.account_name == "SFCU ••••4242"
    assert payroll.account_kind is AccountKind.BANK
    assert payroll.description == "ACH Credit ACME CORP 0000 - PAYROLL"
    assert payroll.deposits_usd == Decimal("1500.00")
    assert payroll.withdrawals_usd == Decimal("0.00")

    assert chk.tx_date == date(2026, 11, 24)
    assert chk.withdrawals_usd == Decimal("275.50")
    assert chk.deposits_usd == Decimal("0.00")
    assert chk.comments == "Check #1088"


def test_parse_chase_bank_csv_with_check_number() -> None:
    csv_text = (
        "Details,Posting Date,Description,Amount,Type,Balance,Check or Slip #\n"
        "DEBIT,02/03/2025,CHASE CREDIT CRD AUTOPAY,-1850.40,ACH_DEBIT,12000.00,\n"
        "DSLIP,02/05/2025,CHECK 1042,-350.00,CHECK_PAID,11650.00,1042\n"
        "CREDIT,02/10/2025,INTEREST PAYMENT,12.34,ACCT_XFER,11662.34,\n"
    )
    res = parse_bank_csv(csv_text, account_name_override="Chase Joint Checking")
    assert res.detected_format is BankCsvFormat.CHASE_BANK
    assert len(res.transactions) == 3

    cc, chk, intr = res.transactions
    assert cc.account_name == "Chase Joint Checking"
    assert cc.withdrawals_usd == Decimal("1850.40")
    assert chk.comments == "Check #1042"
    assert chk.withdrawals_usd == Decimal("350.00")
    assert intr.deposits_usd == Decimal("12.34")
    assert intr.withdrawals_usd == Decimal("0.00")


def test_parse_chase_credit_card_csv() -> None:
    csv_text = (
        "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
        "03/01/2025,03/02/2025,TRADER JOES #123,Groceries,Sale,-124.55,\n"
        "03/05/2025,03/05/2025,AUTOMATIC PAYMENT - THANK YOU,,Payment,2400.00,\n"
        "03/08/2025,03/09/2025,UNITED AIRLINES,Travel,Return,310.00,Flight credit\n"
    )
    res = parse_bank_csv(csv_text)
    assert res.detected_format is BankCsvFormat.CHASE_CARD
    assert len(res.transactions) == 3

    grocery, pymt, refund = res.transactions
    assert grocery.account_kind is AccountKind.CREDIT_CARD
    assert grocery.withdrawals_usd == Decimal("124.55")
    assert grocery.issuer_category == "Groceries"
    assert grocery.eligible_expense is EligibilityStatus.UNREVIEWED

    assert pymt.deposits_usd == Decimal("2400.00")
    assert pymt.expense_type == "CC Payment"
    assert pymt.eligible_expense is EligibilityStatus.EXCLUDED
    assert pymt.eligible_deposit is DepositEligibility.NO
    assert pymt.is_refund_offset is False

    assert refund.deposits_usd == Decimal("310.00")
    assert refund.is_refund_offset is True
    assert refund.deposit_type == "Refund"
    assert refund.comments == "Flight credit"


def test_parse_capital_one_credit_card_csv() -> None:
    csv_text = (
        "Transaction Date,Posted Date,Card No.,Description,Category,Debit,Credit\n"
        "2025-04-02,2025-04-03,9876,WHOLE FOODS MARKET,Groceries,88.12,\n"
        "2025-04-10,2025-04-10,9876,CAPITAL ONE AUTOPAY PYMT,Payment/Credit,,1500.00\n"
        "2025-04-12,2025-04-13,9876,REI CO-OP RETURN,Merchandise,,45.00\n"
    )
    res = parse_bank_csv(csv_text)
    assert res.detected_format is BankCsvFormat.CAPITAL_ONE
    assert len(res.transactions) == 3

    wf, pymt, ret = res.transactions
    assert wf.account_name == "Capital One ••••9876"
    assert wf.account_kind is AccountKind.CREDIT_CARD
    assert wf.withdrawals_usd == Decimal("88.12")
    assert wf.issuer_category == "Groceries"

    assert pymt.deposits_usd == Decimal("1500.00")
    assert pymt.expense_type == "CC Payment"
    assert pymt.eligible_expense is EligibilityStatus.EXCLUDED
    assert pymt.is_refund_offset is False

    assert ret.deposits_usd == Decimal("45.00")
    assert ret.is_refund_offset is True


def test_parse_discover_credit_card_inverted_sign_convention() -> None:
    csv_text = (
        "Trans. Date,Post Date,Description,Amount,Category\n"
        "05/01/2025,05/02/2025,COSTCO WHSE #421,215.80,Wholesale Clubs\n"
        "05/15/2025,05/15/2025,DIRECTPAY FULL BALANCE,-850.00,Payments and Credits\n"
        "05/18/2025,05/19/2025,AMAZON MKTPLACE RETURN,-29.99,Merchandise\n"
    )
    res = parse_bank_csv(csv_text)
    assert res.detected_format is BankCsvFormat.DISCOVER
    assert len(res.transactions) == 3

    costco, pymt, ret = res.transactions
    # Discover positive amount = spend
    assert costco.withdrawals_usd == Decimal("215.80")
    assert costco.deposits_usd == Decimal("0.00")
    assert costco.issuer_category == "Wholesale Clubs"

    # Discover negative amount = payment or refund
    assert pymt.deposits_usd == Decimal("850.00")
    assert pymt.withdrawals_usd == Decimal("0.00")
    assert pymt.expense_type == "CC Payment"
    assert pymt.eligible_expense is EligibilityStatus.EXCLUDED
    assert pymt.is_refund_offset is False

    assert ret.deposits_usd == Decimal("29.99")
    assert ret.is_refund_offset is True


def test_parse_citi_credit_card_skips_pending_and_handles_negative_credits() -> None:
    csv_text = (
        "Status,Date,Description,Debit,Credit,Member Name\n"
        "Pending,06/20/2025,PENDING HOTEL HOLD,250.00,,JANE DOE\n"
        "Cleared,06/10/2025,HOME DEPOT #1102,164.25,,JANE DOE\n"
        "Cleared,06/15/2025,AUTOPAY 9999900001 PAYMENT - THANK YOU,,-1200.00,JANE DOE\n"
        "Cleared,06/18/2025,TARGET RETURN,,-18.50,JANE DOE\n"
    )
    res = parse_bank_csv(csv_text)
    assert res.detected_format is BankCsvFormat.CITI
    assert res.skipped_pending_count == 1
    assert any("Pending" in w for w in res.warnings)
    assert len(res.transactions) == 3

    hd, pymt, ret = res.transactions
    assert hd.withdrawals_usd == Decimal("164.25")
    assert hd.comments == "Cardholder: JANE DOE"
    assert pymt.deposits_usd == Decimal("1200.00")
    assert pymt.expense_type == "CC Payment"
    assert pymt.eligible_expense is EligibilityStatus.EXCLUDED
    assert ret.deposits_usd == Decimal("18.50")
    assert ret.is_refund_offset is True


def test_generic_csv_column_mapper_both_amount_and_split_columns() -> None:
    csv_single = (
        "TxDate,Merchant,Amt,Cat\n"
        "2025-07-01,PG&E Utility,-185.00,Utilities\n"
        "2025-07-02,Refund Credit,20.00,Utilities\n"
    )
    assert detect_bank_csv_format(detect_csv_headers(csv_single)) is None
    res = parse_bank_csv(
        csv_single,
        fmt=BankCsvFormat.CUSTOM,
        custom_mapping=GenericColumnMapping(
            date_col="TxDate",
            description_col="Merchant",
            amount_col="Amt",
            category_col="Cat",
            positive_is_spend=False,
            source_bank="mybank",
            account_name="My Checking",
            account_kind=AccountKind.BANK,
        ),
    )
    assert res.detected_format is BankCsvFormat.CUSTOM
    assert len(res.transactions) == 2
    assert res.transactions[0].withdrawals_usd == Decimal("185.00")
    assert res.transactions[1].deposits_usd == Decimal("20.00")

    csv_pos_spend = (
        "TxDate,Merchant,Amt\n"
        "2025-07-05,COFFEE SHOP,6.25\n"
        "2025-07-06,ONLINE PAYMENT,-100.00\n"
    )
    res_pos = parse_bank_csv(
        csv_pos_spend,
        fmt=BankCsvFormat.CUSTOM,
        custom_mapping=GenericColumnMapping(
            date_col="TxDate",
            description_col="Merchant",
            amount_col="Amt",
            positive_is_spend=True,
            source_bank="othercard",
            account_name="Other Card",
            account_kind=AccountKind.CREDIT_CARD,
        ),
    )
    assert res_pos.transactions[0].withdrawals_usd == Decimal("6.25")
    assert res_pos.transactions[1].deposits_usd == Decimal("100.00")
    assert res_pos.transactions[1].expense_type == "CC Payment"
    assert res_pos.transactions[1].eligible_expense is EligibilityStatus.EXCLUDED


def test_malformed_csv_raises_clear_parse_error() -> None:
    bad_date = "Date,Account,Description,Deposits,Withdrawals\nNOT-A-DATE,Checking,Test,,10.00\n"
    with pytest.raises(BankCsvParseError, match="unrecognized date"):
        parse_bank_csv(bad_date)

    bad_amt = "Date,Account,Description,Deposits,Withdrawals\n01/01/2025,Checking,Test,,abc\n"
    with pytest.raises(BankCsvParseError, match="invalid Withdrawals amount"):
        parse_bank_csv(bad_amt)

    unknown = "ColA,ColB\n1,2\n"
    with pytest.raises(BankCsvParseError, match="Could not auto-detect"):
        parse_bank_csv(unknown)
