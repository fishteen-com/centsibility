"""Unit tests for Phase 8B Spending Analyzer: 1-to-N splits, refunds, and Double-Count Guard."""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import load_workbook

from centsibility.domain.expense_analyzer import (
    SplitPartInput,
    apply_rules_to_transaction,
    build_category_group_editor_data,
    build_nested_annual_report,
    build_nested_yoy_report,
    build_split_children,
    build_starter_rules,
    compute_annual_expense_summary,
    compute_reconciliation_report,
    compute_yoy_comparison,
    find_double_count_candidates,
    group_unreviewed_withdrawals,
    match_checking_cc_payments_to_cards,
)
from centsibility.export.expense_export import (
    export_annual_summary_csv_bytes,
    export_expenses_workbook_bytes,
    export_transactions_csv_bytes,
    export_yoy_csv_bytes,
    neutralize_spreadsheet_text,
)
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    AccountKind,
    AnnualReconciliationItem,
    BankTransaction,
    DepositEligibility,
    EligibilityStatus,
    ExpenseCategoryGroupOverride,
    ReconciliationBucketKind,
    ReconciliationSourceMode,
)


def _sample_tx(
    *,
    tx_id: str = "tx1",
    tax_year: int = 2025,
    tx_date: date | None = None,
    desc: str = "COSTCO WHSE",
    account_kind: AccountKind = AccountKind.BANK,
    withdrawals: str = "200.00",
    deposits: str = "0.00",
    expense_type: str = "Shopping",
    eligible: EligibilityStatus = EligibilityStatus.DISCRETIONARY,
    rule_id: str | None = None,
) -> BankTransaction:
    resolved_date = tx_date if tx_date is not None else date(tax_year, 4, 15)
    return BankTransaction(
        id=tx_id,
        tax_year=resolved_date.year,
        source_bank="sfcu" if account_kind is AccountKind.BANK else "chase_card",
        account_name="Checking" if account_kind is AccountKind.BANK else "Sapphire",
        account_kind=account_kind,
        tx_date=resolved_date,
        description=desc,
        withdrawals_usd=Decimal(withdrawals),
        deposits_usd=Decimal(deposits),
        expense_type=expense_type,
        eligible_expense=eligible,
        rule_id=rule_id,
    )


def test_split_children_enforce_exact_decimal_cent_sum() -> None:
    parent = _sample_tx(withdrawals="200.00")
    children = build_split_children(
        parent,
        [
            SplitPartInput(
                amount_usd=Decimal("120.55"),
                expense_type="Groceries",
                eligible_expense=EligibilityStatus.FIXED,
                comments="Food",
            ),
            SplitPartInput(
                amount_usd=Decimal("79.45"),
                expense_type="Home Maintenance",
                eligible_expense=EligibilityStatus.FIXED,
                comments="Tools",
            ),
        ],
    )
    assert len(children) == 2
    assert sum((c.withdrawals_usd for c in children), Decimal("0.00")) == Decimal("200.00")
    assert all(c.parent_tx_id == parent.id for c in children)
    assert all(c.import_fingerprint is None for c in children)
    assert all(c.is_manual_override for c in children)

    # Off by $0.01 must fail
    with pytest.raises(ValueError, match="must equal parent amount"):
        build_split_children(
            parent,
            [
                SplitPartInput(amount_usd=Decimal("120.55")),
                SplitPartInput(amount_usd=Decimal("79.44")),
            ],
        )

    # Single part must fail
    with pytest.raises(ValueError, match="at least 2 parts"):
        build_split_children(parent, [SplitPartInput(amount_usd=Decimal("200.00"))])

    # Non-positive part must fail
    with pytest.raises(ValueError, match="greater than"):
        build_split_children(
            parent,
            [
                SplitPartInput(amount_usd=Decimal("200.00")),
                SplitPartInput(amount_usd=Decimal("0.00")),
            ],
        )

    # Nested split of a child must fail
    with pytest.raises(ValueError, match="Cannot split a split child"):
        build_split_children(
            children[0],
            [
                SplitPartInput(amount_usd=Decimal("60.00")),
                SplitPartInput(amount_usd=Decimal("60.55")),
            ],
        )


def test_sqlite_split_unsplit_and_child_delete_protection(tmp_path: Path) -> None:
    store = CentsibilityStore(db_path=tmp_path / "split.db")
    parent = _sample_tx(tx_id="p1", withdrawals="150.00")
    store.insert_bank_transactions([parent])

    children = store.split_bank_transaction(
        "p1",
        [
            SplitPartInput(amount_usd=Decimal("100.00"), expense_type="Groceries"),
            SplitPartInput(amount_usd=Decimal("50.00"), expense_type="Pet Care"),
        ],
    )
    assert len(children) == 2

    # Active queries exclude split parent and include only the 2 exact-sum children
    rows, total_count, sum_wdr, _, _ = store.query_bank_transactions(tax_year=2025)
    assert total_count == 2
    assert sum_wdr == Decimal("150.00")
    assert {r.expense_type for r in rows} == {"Groceries", "Pet Care"}

    # Deleting a split child directly is blocked so cent-sum integrity cannot be broken
    with pytest.raises(ValueError, match="Unsplit"):
        store.delete_bank_transaction(children[0].id)
    deleted, skipped = store.delete_bank_transactions([children[0].id])
    assert deleted == 0
    assert skipped == 1

    # Unsplit restores original parent and removes children
    assert store.unsplit_bank_transaction("p1") is True
    rows_after, count_after, sum_after, _, _ = store.query_bank_transactions(tax_year=2025)
    assert count_after == 1
    assert sum_after == Decimal("150.00")
    assert rows_after[0].id == "p1"
    assert rows_after[0].is_split_parent is False


def test_double_count_guard_detection_exclude_and_dismiss(tmp_path: Path) -> None:
    store = CentsibilityStore(db_path=tmp_path / "dc.db")
    cc_2025 = _sample_tx(
        tx_id="bank_cc_2025",
        tax_year=2025,
        account_kind=AccountKind.BANK,
        withdrawals="1200.00",
        expense_type="Credit Card",
        eligible=EligibilityStatus.DISCRETIONARY,
        rule_id="rule_cc",
    )
    cc_2024 = _sample_tx(
        tx_id="bank_cc_2024",
        tax_year=2024,
        account_kind=AccountKind.BANK,
        withdrawals="950.00",
        expense_type="Credit Card",
        eligible=EligibilityStatus.DISCRETIONARY,
        rule_id="rule_cc",
    )
    card_2025 = _sample_tx(
        tx_id="card_purchase_2025",
        tax_year=2025,
        account_kind=AccountKind.CREDIT_CARD,
        withdrawals="120.00",
        expense_type="Groceries",
        eligible=EligibilityStatus.FIXED,
    )
    store.insert_bank_transactions([cc_2025, cc_2024, card_2025])

    # Only 2025 has an imported credit-card statement; 2024 checking CC autopay is NOT flagged
    candidates = find_double_count_candidates(
        [cc_2025, cc_2024, card_2025], cc_autopay_rule_ids={"rule_cc"}
    )
    assert set(candidates.keys()) == {2025}
    assert candidates[2025].flagged_count == 1
    assert candidates[2025].flagged_total_usd == Decimal("1200.00")

    # Dismissing clears the flag without marking Eligible = No
    assert store.dismiss_double_count_warning("bank_cc_2025") is True
    assert store.get_double_count_summaries() == {}

    # Add a second 2025 CC autopay and exclude via 1-click exclude_double_count_cc_autopays
    cc_2025_b = _sample_tx(
        tx_id="bank_cc_2025_b",
        tax_year=2025,
        account_kind=AccountKind.BANK,
        withdrawals="800.00",
        expense_type="Credit Card",
        eligible=EligibilityStatus.DISCRETIONARY,
    )
    store.insert_bank_transactions([cc_2025_b])
    excluded = store.exclude_double_count_cc_autopays(2025)
    assert excluded == 1
    updated = store.get_bank_transaction("bank_cc_2025_b")
    assert updated is not None
    assert updated.eligible_expense is EligibilityStatus.EXCLUDED
    assert updated.double_count_status == "excluded_cc_autopay"
    assert store.get_double_count_summaries() == {}


def test_annual_summary_refund_netting_reconciliation_and_yoy_annualization() -> None:
    txs = [
        # 2024 baseline: $1000 Travel (Discretionary) + $2000 Groceries (Fixed) = $3000 Confirmed
        BankTransaction(
            id="y24_1",
            tax_year=2024,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2024, 1, 15),
            description="TRAVEL FLIGHT",
            withdrawals_usd=Decimal("1000.00"),
            expense_type="Travel",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="y24_2",
            tax_year=2024,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2024, 12, 15),
            description="GROCERIES",
            withdrawals_usd=Decimal("2000.00"),
            expense_type="Groceries",
            eligible_expense=EligibilityStatus.FIXED,
        ),
        # 2025: 6 distinct months + refund offset + Fixed + Discretionary + Maybe + Excluded + Pay
        BankTransaction(
            id="y25_travel",
            tax_year=2025,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2025, 1, 10),
            description="=UNITED AIRLINES",
            withdrawals_usd=Decimal("1200.00"),
            expense_type="Travel",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="y25_refund",
            tax_year=2025,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2025, 2, 12),
            description="UNITED REFUND",
            deposits_usd=Decimal("200.00"),
            deposit_type="Refund",
            expense_type="Travel",
            eligible_expense=EligibilityStatus.UNREVIEWED,
            is_refund_offset=True,
        ),
        BankTransaction(
            id="y25_groc",
            tax_year=2025,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2025, 3, 5),
            description="TRADER JOES",
            withdrawals_usd=Decimal("2600.00"),
            expense_type="Groceries",
            eligible_expense=EligibilityStatus.FIXED,
        ),
        BankTransaction(
            id="y25_maybe",
            tax_year=2025,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2025, 4, 2),
            description="CHECK 1050",
            withdrawals_usd=Decimal("600.00"),
            expense_type="Check",
            eligible_expense=EligibilityStatus.MAYBE,
        ),
        BankTransaction(
            id="y25_tax",
            tax_year=2025,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2025, 5, 15),
            description="IRS TREAS",
            withdrawals_usd=Decimal("4000.00"),
            expense_type="Income Tax",
            eligible_expense=EligibilityStatus.EXCLUDED,
        ),
        BankTransaction(
            id="y25_pay",
            tax_year=2025,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2025, 6, 1),
            description="PAYROLL",
            deposits_usd=Decimal("9000.00"),
            deposit_type="Paycheck",
            eligible_deposit=DepositEligibility.YES,
        ),
    ]

    summary = compute_annual_expense_summary(txs, tax_year=2025)
    assert summary.months_covered == 6
    assert summary.is_partial_year is True
    # Fixed (Groceries) = $2600; Discretionary (Travel $1200 - $200 refund) = $1000
    assert summary.by_eligibility["Fixed"].net_annual_usd == Decimal("2600.00")
    assert summary.by_eligibility["Discretionary"].gross_withdrawals_usd == Decimal("1200.00")
    assert summary.by_eligibility["Discretionary"].refund_offsets_usd == Decimal("200.00")
    assert summary.by_eligibility["Discretionary"].net_annual_usd == Decimal("1000.00")
    assert summary.by_eligibility["Confirmed"].net_annual_usd == Decimal("3600.00")
    assert summary.by_eligibility["Confirmed"].monthly_usd == Decimal("300.00")
    assert summary.by_eligibility["Maybe"].net_annual_usd == Decimal("600.00")
    assert summary.by_eligibility["UpperBound"].net_annual_usd == Decimal("4200.00")
    assert summary.by_eligibility["Excluded"].net_annual_usd == Decimal("4000.00")
    assert summary.total_deposits_annual_usd == Decimal("9000.00")

    # Reconciliation: 1 linked bucket (Travel = $1000) + 1 manual bucket (Housing = $1800)
    recon_items = [
        AnnualReconciliationItem(
            id="r1",
            tax_year=2025,
            label="Travel (Linked)",
            bucket_kind=ReconciliationBucketKind.CATEGORY,
            source_mode=ReconciliationSourceMode.LINKED_EXPENSE_TYPE,
            linked_expense_type="Travel",
        ),
        AnnualReconciliationItem(
            id="r2",
            tax_year=2025,
            label="Housing",
            bucket_kind=ReconciliationBucketKind.CATEGORY,
            source_mode=ReconciliationSourceMode.MANUAL,
            annual_amount_usd=Decimal("1800.00"),
        ),
    ]
    recon_conf = compute_reconciliation_report(summary, recon_items, include_maybe=False)
    assert recon_conf.itemized_subtotal_annual_usd == Decimal("2800.00")
    assert recon_conf.residual_difference_annual_usd == Decimal("800.00")
    recon_ub = compute_reconciliation_report(summary, recon_items, include_maybe=True)
    assert recon_ub.target_eligible_annual_usd == Decimal("4200.00")
    assert recon_ub.residual_difference_annual_usd == Decimal("1400.00")

    # YoY raw vs annualized partial year (6 months -> 2x)
    yoy_raw = compute_yoy_comparison(txs, annualize_partial=False)
    assert yoy_raw.years == (2024, 2025)
    conf_row_raw = next(r for r in yoy_raw.summary_rows if r.key == "Confirmed")
    assert conf_row_raw.cells[2024].annual_usd == Decimal("3000.00")
    assert conf_row_raw.cells[2025].annual_usd == Decimal("3600.00")
    assert conf_row_raw.yoy_delta_pct == Decimal("0.2000")

    yoy_ann = compute_yoy_comparison(txs, annualize_partial=True)
    conf_row_ann = next(r for r in yoy_ann.summary_rows if r.key == "Confirmed")
    assert conf_row_ann.cells[2025].annual_usd == Decimal("7200.00")
    assert conf_row_ann.cells[2025].monthly_usd == Decimal("600.00")

    # Formula injection neutralization + CSV / Excel exports
    assert neutralize_spreadsheet_text("=SUM(A1:A5)") == "'=SUM(A1:A5)"
    assert neutralize_spreadsheet_text("+123") == "'+123"
    assert neutralize_spreadsheet_text("Normal Store") == "Normal Store"

    csv_summary = export_annual_summary_csv_bytes(summary, recon_conf).decode("utf-8")
    assert "3600.00" in csv_summary
    assert "800.00" in csv_summary

    csv_yoy = export_yoy_csv_bytes(yoy_raw).decode("utf-8")
    assert "2024_Annual_USD" in csv_yoy
    assert "2025_Annual_USD" in csv_yoy

    csv_tx = export_transactions_csv_bytes(txs).decode("utf-8")
    assert "'=UNITED AIRLINES" in csv_tx

    xlsx_bytes = export_expenses_workbook_bytes(
        summary=summary,
        recon=recon_conf,
        yoy=yoy_raw,
        year_transactions=[t for t in txs if t.tax_year == 2025],
    )
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    assert wb.sheetnames == ["2025 Aggregate", "YoY Aggregate", "2025 Transactions"]
    ws_tx = wb["2025 Transactions"]
    descs = [ws_tx.cell(row=r, column=5).value for r in range(2, ws_tx.max_row + 1)]
    assert "'=UNITED AIRLINES" in descs


def test_sqlite_idempotent_legacy_yes_no_migration(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "legacy.db"
    store = CentsibilityStore(db_path=db_path)
    store.init_db()
    # Simulate legacy rows written before Fixed/Discretionary/Excluded refactor
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            INSERT INTO bank_transactions (
                id, tax_year, source_bank, account_name, account_kind, tx_date,
                description, withdrawals_usd, expense_type, eligible_expense,
                created_at, updated_at
            ) VALUES
                ('m1', 2025, 'chase_card', 'Sapphire', 'credit_card', '2025-01-10',
                 'TRADER JOES', '100.00', 'Groceries', 'Yes', '2025-01-10', '2025-01-10'),
                ('m2', 2025, 'chase_card', 'Sapphire', 'credit_card', '2025-01-11',
                 'RESTAURANT', '80.00', 'Dining', 'Yes', '2025-01-11', '2025-01-11'),
                ('m3', 2025, 'sfcu', 'Checking', 'bank', '2025-01-12',
                 'IRS TREAS', '500.00', 'Income Tax', 'No', '2025-01-12', '2025-01-12'),
                ('m4', 2025, 'sfcu', 'Checking', 'bank', '2025-01-13',
                 'CHECK 101', '200.00', 'Check', 'Maybe', '2025-01-13', '2025-01-13')
            """
        )
        conn.commit()

    # Running init_db() migrates legacy Yes/No cleanly
    store.init_db()
    txs = {t.id: t for t in store.list_bank_transactions()}
    assert txs["m1"].eligible_expense is EligibilityStatus.FIXED
    assert txs["m2"].eligible_expense is EligibilityStatus.DISCRETIONARY
    assert txs["m3"].eligible_expense is EligibilityStatus.EXCLUDED
    assert txs["m4"].eligible_expense is EligibilityStatus.MAYBE


def test_sfcu_starter_rules_smart_cc_payment_matching_and_unreviewed_grouping(
    tmp_path: Path,
) -> None:
    rules = build_starter_rules()
    cc_rule_ids = {r.id for r in rules if r.is_cc_autopay_rule}

    # Verify realistic SFCU bank descriptions match expanded generic starter rules
    samples = [
        (
            "ACH Credit ACME CORP - PAYROLL",
            Decimal("0.00"),
            Decimal("1500.00"),
            "",
            EligibilityStatus.UNREVIEWED,
            "Paycheck",
        ),
        (
            "ACH Debit PAYPAL TRANSFER - TRANSFER",
            Decimal("120.00"),
            Decimal("0.00"),
            "3P Payment",
            EligibilityStatus.MAYBE,
            "",
        ),
        (
            "Withdrawal ZELLE",
            Decimal("75.00"),
            Decimal("0.00"),
            "3P Payment",
            EligibilityStatus.MAYBE,
            "",
        ),
        (
            "Deposit Online Transfer from Savings Regular 4233",
            Decimal("0.00"),
            Decimal("500.00"),
            "",
            EligibilityStatus.UNREVIEWED,
            "Transfer",
        ),
        (
            "Withdrawal Online Transfer to Savings Regular 4233",
            Decimal("500.00"),
            Decimal("0.00"),
            "Transfer",
            EligibilityStatus.EXCLUDED,
            "",
        ),
        (
            "ACH Debit PGANDE WEB ONLINE - WEB ONLINE",
            Decimal("215.40"),
            Decimal("0.00"),
            "Utilities + Insurance",
            EligibilityStatus.FIXED,
            "",
        ),
        (
            "ACH Debit ATT - PAYMENT",
            Decimal("80.00"),
            Decimal("0.00"),
            "Utilities + Insurance",
            EligibilityStatus.FIXED,
            "",
        ),
        (
            "ACH Credit HEALTHEQUITY INC",
            Decimal("0.00"),
            Decimal("320.00"),
            "",
            EligibilityStatus.UNREVIEWED,
            "HSA",
        ),
    ]
    for idx, (desc, wdr, dep, exp_cat, exp_bucket, dep_cat) in enumerate(samples):
        tx = BankTransaction(
            id=f"sfcu_{idx}",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU ••••4242",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 2, 10),
            description=desc,
            withdrawals_usd=wdr,
            deposits_usd=dep,
        )
        tagged, _ = apply_rules_to_transaction(tx, rules)
        if wdr > Decimal("0.00"):
            assert tagged.expense_type == exp_cat, f"Failed on {desc}"
            assert tagged.eligible_expense is exp_bucket, f"Failed bucket on {desc}"
        if dep > Decimal("0.00"):
            assert tagged.deposit_type == dep_cat, f"Failed deposit on {desc}"

    # Smart CC payment matcher: exact amount within ±5 days -> auto-Excluded as transfer;
    # unmatched card issuer (Amex CSV not imported) stays Unreviewed (NOT Discretionary!)
    store = CentsibilityStore(db_path=tmp_path / "cc_match.db")
    store.seed_starter_categorization_rules(rules)

    chase_autopay = apply_rules_to_transaction(
        BankTransaction(
            id="b_chase",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 3, 10),
            description="ACH Debit CHASE CREDIT CRD AUTOPAY",
            withdrawals_usd=Decimal("1842.55"),
        ),
        rules,
    )[0]
    amex_autopay = apply_rules_to_transaction(
        BankTransaction(
            id="b_amex",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 3, 12),
            description="ACH Debit AMEX EPAYMENT",
            withdrawals_usd=Decimal("410.00"),
        ),
        rules,
    )[0]
    chase_card_payment = BankTransaction(
        id="c_chase_pmt",
        tax_year=2026,
        source_bank="chase_card",
        account_name="Sapphire",
        account_kind=AccountKind.CREDIT_CARD,
        tx_date=date(2026, 3, 12),
        description="AUTOMATIC PAYMENT - THANK YOU",
        deposits_usd=Decimal("1842.55"),
        deposit_type="CC Payment",
        expense_type="CC Payment",
        eligible_expense=EligibilityStatus.EXCLUDED,
    )
    assert chase_autopay.eligible_expense is EligibilityStatus.UNREVIEWED
    assert amex_autopay.eligible_expense is EligibilityStatus.UNREVIEWED

    match_res = match_checking_cc_payments_to_cards(
        [chase_autopay, amex_autopay, chase_card_payment],
        cc_autopay_rule_ids=cc_rule_ids,
    )
    assert match_res.exact_matched_tx_ids == ("b_chase",)
    assert match_res.unmatched_cc_autopay_count == 1

    store.insert_bank_transactions([chase_autopay, amex_autopay, chase_card_payment])
    exact_cnt, issuer_cnt = store.auto_match_cc_payments()
    assert exact_cnt == 1
    assert issuer_cnt == 0
    chase_after = store.get_bank_transaction("b_chase")
    amex_after = store.get_bank_transaction("b_amex")
    assert chase_after is not None
    assert chase_after.expense_type == "CC Payment"
    assert chase_after.eligible_expense is EligibilityStatus.EXCLUDED
    assert chase_after.double_count_status == "matched_cc_payment"
    assert amex_after is not None
    assert amex_after.eligible_expense is EligibilityStatus.UNREVIEWED

    # Unreviewed merchant grouping strips variable reference numbers and sorts by total USD
    unrev = [
        BankTransaction(
            id="u1",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 1, 5),
            description="ACH Debit CREDIT UNION 44750001 - PPD",
            withdrawals_usd=Decimal("3200.00"),
        ),
        BankTransaction(
            id="u2",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 2, 5),
            description="ACH Debit CREDIT UNION 44750001 - PPD",
            withdrawals_usd=Decimal("3200.00"),
        ),
        BankTransaction(
            id="u3",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 2, 10),
            description="LOCAL BAKERY 02/10",
            withdrawals_usd=Decimal("25.00"),
        ),
    ]
    groups = group_unreviewed_withdrawals(unrev)
    assert len(groups) == 2
    assert groups[0].tx_count == 2
    assert groups[0].total_withdrawals_usd == Decimal("6400.00")
    assert "44750001" not in groups[0].suggested_pattern
    assert "CREDIT UNION" in groups[0].suggested_pattern


def test_quick_triage_suggested_pattern_matches_100_pct_when_id_sits_in_middle() -> None:
    """Regression: variable ID in the middle (e.g. Remitly) suggests a valid CONTAINS pattern."""
    from centsibility.storage.models import CategorizationRule, RuleDirection, RuleMatchMode

    remitly_txs = [
        BankTransaction(
            id=f"rem_{i}",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, i + 1, 5),
            description=f"ACH Debit REMITLY INC R90210{i:02d} B - REMITTANCE",
            withdrawals_usd=Decimal("500.00"),
        )
        for i in range(6)
    ]
    # Also test a description where the ID sits right after a generic bank prefix
    generic_prefix_tx = BankTransaction(
        id="gp_1",
        tax_year=2026,
        source_bank="sfcu",
        account_name="SFCU Checking",
        account_kind=AccountKind.BANK,
        tx_date=date(2026, 2, 1),
        description="ACH Debit 98765432 ACME INSURANCE",
        withdrawals_usd=Decimal("150.00"),
    )

    groups = group_unreviewed_withdrawals([*remitly_txs, generic_prefix_tx])
    assert len(groups) == 2

    rem_group = groups[0]
    assert rem_group.tx_count == 6
    assert rem_group.suggested_pattern == "ACH Debit REMITLY INC"

    # Creating a CONTAINS rule with the suggested pattern MUST match all 6 Remitly rows!
    rule = CategorizationRule(
        id="r_rem",
        name=rem_group.suggested_pattern,
        priority=70,
        source_bank=rem_group.source_bank,
        account_kind=rem_group.account_kind,
        direction=RuleDirection.WITHDRAWAL,
        match_mode=RuleMatchMode.CONTAINS,
        pattern=rem_group.suggested_pattern,
        expense_type="Transfer",
        eligible_expense=EligibilityStatus.EXCLUDED,
    )
    matched_count = 0
    for tx in remitly_txs:
        tagged, matched = apply_rules_to_transaction(tx, [rule])
        assert matched is not None
        assert tagged.expense_type == "Transfer"
        assert tagged.eligible_expense is EligibilityStatus.EXCLUDED
        matched_count += 1
    assert matched_count == 6

    # Generic prefix before variable ID must NOT suggest bare "ACH Debit"
    gp_group = groups[1]
    assert gp_group.suggested_pattern == "ACME INSURANCE"

    # Checking rows already tagged `Credit Card` (Unreviewed) are excluded from Quick-Triage
    cc_tx = BankTransaction(
        id="cc_wait",
        tax_year=2026,
        source_bank="sfcu",
        account_name="SFCU Checking",
        account_kind=AccountKind.BANK,
        tx_date=date(2026, 2, 15),
        description="ACH Debit CHASE CREDIT CRD AUTOPAY",
        withdrawals_usd=Decimal("3400.00"),
        expense_type="Credit Card",
        eligible_expense=EligibilityStatus.UNREVIEWED,
    )
    groups_with_cc = group_unreviewed_withdrawals([*remitly_txs, cc_tx])
    assert len(groups_with_cc) == 1
    assert groups_with_cc[0].suggested_pattern == "ACH Debit REMITLY INC"


def test_hybrid_multi_card_per_issuer_double_count_and_track_via_checking(tmp_path: Path) -> None:
    """Importing Chase card CSV only flags Chase checking autopays — never Discover or Citi!"""
    store = CentsibilityStore(db_path=tmp_path / "hybrid_cards.db")
    rules = build_starter_rules()
    store.seed_starter_categorization_rules(rules)
    active_rules = store.list_categorization_rules(enabled_only=True)

    # Checking has autopays for Chase (imported), Discover (NOT imported), and Citi (NOT imported)
    raw_txs = [
        # Chase Sapphire autopay that exact-matches card payment
        BankTransaction(
            id="b_chase_exact",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 4, 10),
            description="ACH Debit CHASE CREDIT CRD AUTOPAY",
            withdrawals_usd=Decimal("2450.00"),
        ),
        # Second Chase card (e.g. Amazon Chase, CSV not imported) — same issuer, no exact match
        BankTransaction(
            id="b_chase_second",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 4, 18),
            description="ACH Debit CHASE CREDIT CRD AUTOPAY",
            withdrawals_usd=Decimal("180.00"),
        ),
        # Discover (small card, CSV intentionally not imported)
        BankTransaction(
            id="b_disc",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 4, 12),
            description="ACH Debit DISCOVER E-PAYMENT",
            withdrawals_usd=Decimal("320.00"),
        ),
        # Citi (small card, CSV intentionally not imported)
        BankTransaction(
            id="b_citi",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 4, 15),
            description="ACH Debit CITI AUTOPAY",
            withdrawals_usd=Decimal("195.00"),
        ),
        # Imported Chase card CSV (purchase + CC payment matching $2450)
        BankTransaction(
            id="c_chase_buy",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 4, 2),
            description="WHOLE FOODS",
            issuer_category="Groceries",
            withdrawals_usd=Decimal("2450.00"),
        ),
        BankTransaction(
            id="c_chase_pmt",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 4, 11),
            description="AUTOMATIC PAYMENT - THANK YOU",
            deposits_usd=Decimal("2450.00"),
            deposit_type="CC Payment",
            expense_type="CC Payment",
            eligible_expense=EligibilityStatus.EXCLUDED,
        ),
    ]
    tagged = [apply_rules_to_transaction(t, active_rules)[0] for t in raw_txs]
    store.insert_bank_transactions(tagged)

    # Exact-match auto-excludes ONLY b_chase_exact ($2450), preserving b_chase_second ($180)
    exact_cnt, flagged_cnt = store.auto_match_cc_payments()
    assert exact_cnt == 1
    assert flagged_cnt == 1

    # Double-Count Guard flags ONLY Chase ($180) — NEVER Discover ($320) or Citi ($195)!
    dc = store.get_double_count_summaries()
    assert set(dc.keys()) == {2026}
    assert dc[2026].flagged_tx_ids == ("b_chase_second",)
    assert dc[2026].flagged_issuers == ("Chase",)

    # 1-click "Track via Checking" for Discover tags b_disc as Credit Card (Discover)/Discretionary
    # and updates the Discover starter rule for future imports
    tx_cnt, rule_cnt = store.track_cc_issuer_via_checking(
        "discover", spend_bucket=EligibilityStatus.DISCRETIONARY, tax_year=2026
    )
    assert tx_cnt == 1
    assert rule_cnt == 1
    disc_after = store.get_bank_transaction("b_disc")
    assert disc_after is not None
    assert disc_after.expense_type == "Credit Card (Discover)"
    assert disc_after.eligible_expense is EligibilityStatus.DISCRETIONARY

    # If Discover CSV IS imported later with a matching $320 payment, exact-match STILL catches it!
    store.insert_bank_transactions(
        [
            BankTransaction(
                id="c_disc_pmt",
                tax_year=2026,
                source_bank="discover",
                account_name="Discover It",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, 4, 13),
                description="DIRECTPAY FULL BALANCE",
                deposits_usd=Decimal("320.00"),
                deposit_type="CC Payment",
                expense_type="CC Payment",
                eligible_expense=EligibilityStatus.EXCLUDED,
            )
        ]
    )
    exact_cnt2, _ = store.auto_match_cc_payments()
    assert exact_cnt2 == 1
    disc_excluded = store.get_bank_transaction("b_disc")
    assert disc_excluded is not None
    assert disc_excluded.eligible_expense is EligibilityStatus.EXCLUDED
    assert disc_excluded.double_count_status == "matched_cc_payment"

    # Regression: clicking "Exclude as Transfer" for an issuer MUST exclude even rows that
    # previously had double_count_status='dismissed' while still Unreviewed / Credit Card!
    store.dismiss_double_count_warning("b_chase_second")
    excl_chase = store.exclude_cc_issuer_checking_payments("chase_card", tax_year=2026)
    assert excl_chase == 1
    chase2_after = store.get_bank_transaction("b_chase_second")
    assert chase2_after is not None
    assert chase2_after.expense_type == "CC Payment"
    assert chase2_after.eligible_expense is EligibilityStatus.EXCLUDED
    # Citi row was untouched
    citi_after = store.get_bank_transaction("b_citi")
    assert citi_after is not None
    assert citi_after.eligible_expense is EligibilityStatus.UNREVIEWED


def test_row_level_cc_payment_matching_two_cards_same_issuer_and_cycle_charges() -> None:
    """Each bank CC payment shows matched card payment + exact cycle charges or 2nd-card flag."""
    from centsibility.domain.expense_analyzer import group_unmatched_cc_autopays_by_issuer

    bank_txs = [
        # Card #1 (Chase Sapphire CSV imported)
        BankTransaction(
            id="b_chase_1",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 2, 19),
            description="ACH Debit CHASE CREDIT CRD EPAY",
            withdrawals_usd=Decimal("650.00"),
            expense_type="Credit Card",
            eligible_expense=EligibilityStatus.UNREVIEWED,
        ),
        # Card #2 (2nd Chase card, no CSV imported)
        BankTransaction(
            id="b_chase_2",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 2, 22),
            description="ACH Debit CHASE CREDIT CRD EPAY",
            withdrawals_usd=Decimal("185.00"),
            expense_type="Credit Card",
            eligible_expense=EligibilityStatus.UNREVIEWED,
        ),
        # Capital One CSV imported WITHOUT payment lines — matches collection of charges!
        BankTransaction(
            id="b_capone",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 2, 20),
            description="ACH Debit CAPITAL ONE MOBILE PMT",
            withdrawals_usd=Decimal("300.00"),
            expense_type="Credit Card",
            eligible_expense=EligibilityStatus.UNREVIEWED,
        ),
        # Discover (no CSV imported)
        BankTransaction(
            id="b_disc",
            tax_year=2026,
            source_bank="sfcu",
            account_name="SFCU Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 2, 21),
            description="ACH Debit DISCOVER E-PAYMENT",
            withdrawals_usd=Decimal("140.00"),
            expense_type="Credit Card",
            eligible_expense=EligibilityStatus.UNREVIEWED,
        ),
    ]

    card_txs = [
        # Chase Sapphire January statement charges summing to $650.00 + next-cycle Feb charge
        BankTransaction(
            id="c_sap_1",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Chase Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 1, 5),
            description="TRADER JOES",
            withdrawals_usd=Decimal("120.00"),
            expense_type="Groceries",
            eligible_expense=EligibilityStatus.FIXED,
        ),
        BankTransaction(
            id="c_sap_2",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Chase Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 1, 12),
            description="DELTA AIRLINES",
            withdrawals_usd=Decimal("450.00"),
            expense_type="Travel",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="c_sap_3",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Chase Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 1, 20),
            description="WHOLE FOODS",
            withdrawals_usd=Decimal("80.00"),
            expense_type="Groceries",
            eligible_expense=EligibilityStatus.FIXED,
        ),
        BankTransaction(
            id="c_sap_next",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Chase Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 2, 2),
            description="BLUE BOTTLE COFFEE",
            withdrawals_usd=Decimal("14.00"),
            expense_type="Dining",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="c_sap_pmt",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Chase Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 2, 18),
            description="PAYMENT THANK YOU - WEB",
            deposits_usd=Decimal("650.00"),
            deposit_type="CC Payment",
            expense_type="CC Payment",
            eligible_expense=EligibilityStatus.EXCLUDED,
        ),
        # Capital One charges (no CC Payment row in CSV) summing exactly to $300.00
        BankTransaction(
            id="c_cap_1",
            tax_year=2026,
            source_bank="capital_one",
            account_name="Venture X",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 1, 18),
            description="TARGET",
            withdrawals_usd=Decimal("210.00"),
            expense_type="Shopping",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="c_cap_2",
            tax_year=2026,
            source_bank="capital_one",
            account_name="Venture X",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 1, 28),
            description="SHELL OIL",
            withdrawals_usd=Decimal("90.00"),
            expense_type="Gas / Auto",
            eligible_expense=EligibilityStatus.FIXED,
        ),
    ]

    groups = group_unmatched_cc_autopays_by_issuer(
        bank_txs,
        imported_card_issuers={"chase_card", "capital_one"},
        card_txs_in_scope=card_txs,
    )
    by_key = {g.issuer_key: g for g in groups}

    chase = by_key["chase_card"]
    assert chase.tx_count == 2
    assert chase.exact_match_count == 1
    assert chase.likely_second_card_count == 1
    assert chase.imported_card_accounts == ("Chase Sapphire",)

    chase_by_id = {r.tx.id: r for r in chase.rows}
    r1 = chase_by_id["b_chase_1"]
    assert r1.match_status == "exact_payment"
    assert r1.matched_card_account == "Chase Sapphire"
    assert r1.matched_payment_usd == Decimal("650.00")
    assert r1.suggested_action == "exclude"
    assert r1.cycle_evidence is not None
    assert r1.cycle_evidence.is_exact_sum is True
    assert r1.cycle_evidence.charge_count == 3
    assert r1.cycle_evidence.net_charges_usd == Decimal("650.00")
    assert {c.description for c in r1.cycle_evidence.charges} == {
        "TRADER JOES",
        "DELTA AIRLINES",
        "WHOLE FOODS",
    }

    r2 = chase_by_id["b_chase_2"]
    assert r2.match_status == "likely_second_card"
    assert r2.suggested_action == "skip"
    assert r2.default_card_label == "Credit Card (Chase #2)"
    assert "$650.00" in r2.nearby_payment_hint

    cap = by_key["capital_one"]
    assert cap.possible_match_count == 1
    cap_row = cap.rows[0]
    assert cap_row.match_status == "possible_cycle"
    assert cap_row.cycle_evidence is not None
    assert cap_row.cycle_evidence.is_exact_sum is True
    assert cap_row.cycle_evidence.charge_count == 2
    assert cap_row.cycle_evidence.net_charges_usd == Decimal("300.00")

    disc = by_key["discover"]
    assert disc.has_imported_card_csv is False
    assert disc.rows[0].match_status == "no_card_csv"
    assert disc.rows[0].default_card_label == "Credit Card (Discover)"


def test_nested_annual_and_yoy_reports_type_first_defaults_overrides_and_tp_migration(
    tmp_path: Path,
) -> None:
    """3-tier nested report groups by Spend Type first, then Parent Group (no Fixed/Disc mixing)."""
    import sqlite3

    txs = [
        # 2024: Housing + Car + Groceries (Fixed) + Dining (Discretionary)
        _sample_tx(
            tx_id="n24_h",
            tax_year=2024,
            withdrawals="24000.00",
            expense_type="Housing",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n24_pt",
            tax_year=2024,
            withdrawals="6000.00",
            expense_type="Property Tax",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n24_gas",
            tax_year=2024,
            withdrawals="1200.00",
            expense_type="Gas & Auto",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n24_din",
            tax_year=2024,
            withdrawals="2400.00",
            expense_type="Dining",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # 2025: full Housing nest, Car nest, separate Home Services + Home Improvement,
        # independent Pet Care / Groceries / Dining, mixed-bucket Home Maintenance test,
        # Maybe 3P Payment, and Excluded Transfer
        _sample_tx(
            tx_id="n25_h",
            tax_year=2025,
            withdrawals="24000.00",
            expense_type="Housing",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_heloc",
            tax_year=2025,
            withdrawals="3600.00",
            expense_type="HELOC",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_pt",
            tax_year=2025,
            withdrawals="7200.00",
            expense_type="Property Tax",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_util",
            tax_year=2025,
            withdrawals="4800.00",
            expense_type="Utilities & Insurance",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_hm",
            tax_year=2025,
            withdrawals="2400.00",
            expense_type="Home Maintenance",
            eligible=EligibilityStatus.FIXED,
        ),
        # Discretionary Home Maintenance must NEVER mix into Fixed Housing!
        _sample_tx(
            tx_id="n25_hm_disc",
            tax_year=2025,
            withdrawals="600.00",
            expense_type="Home Maintenance",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="n25_hs",
            tax_year=2025,
            withdrawals="1800.00",
            expense_type="Home Services",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_hi",
            tax_year=2025,
            withdrawals="1200.00",
            expense_type="Home Improvement",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="n25_gas",
            tax_year=2025,
            withdrawals="1500.00",
            expense_type="Gas / Auto",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_reg",
            tax_year=2025,
            withdrawals="300.00",
            expense_type="Car Registration",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_cm",
            tax_year=2025,
            withdrawals="600.00",
            expense_type="Car Maintenance",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_groc",
            tax_year=2025,
            withdrawals="6000.00",
            expense_type="Groceries",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_pet",
            tax_year=2025,
            withdrawals="900.00",
            expense_type="Pet Care",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="n25_din",
            tax_year=2025,
            withdrawals="3000.00",
            expense_type="Dining",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="n25_3p",
            tax_year=2025,
            withdrawals="500.00",
            expense_type="3P Payment",
            eligible=EligibilityStatus.MAYBE,
        ),
        _sample_tx(
            tx_id="n25_xfer",
            tax_year=2025,
            withdrawals="4000.00",
            expense_type="Transfer",
            eligible=EligibilityStatus.EXCLUDED,
        ),
    ]

    summary_2025 = compute_annual_expense_summary(txs, tax_year=2025)
    nested = build_nested_annual_report(summary_2025, scope="confirmed")
    assert [s.eligible_expense for s in nested.sections] == [
        EligibilityStatus.FIXED,
        EligibilityStatus.DISCRETIONARY,
    ]

    fixed_sec = nested.sections[0]
    fixed_groups = {g.parent_group: g for g in fixed_sec.groups}
    # Housing nests all 5 Fixed housing subcategories and excludes Home Services & Disc. Maint.
    housing = fixed_groups["Housing"]
    assert housing.has_nested_children is True
    assert housing.net_annual_usd == Decimal("42000.00")
    assert housing.monthly_usd == Decimal("3500.00")
    assert {c.row.expense_type for c in housing.children} == {
        "Housing",
        "HELOC",
        "Property Tax",
        "Utilities & Insurance",
        "Home Maintenance",
    }

    # Home Services stays independent (separate from Housing)
    home_svc = fixed_groups["Home Services"]
    assert home_svc.has_nested_children is False
    assert home_svc.net_annual_usd == Decimal("1800.00")

    # Car nests Gas / Auto, Car Registration, Car Maintenance
    car = fixed_groups["Car"]
    assert car.has_nested_children is True
    assert car.net_annual_usd == Decimal("2400.00")
    assert {c.row.expense_type for c in car.children} == {
        "Gas / Auto",
        "Car Registration",
        "Car Maintenance",
    }

    # Groceries and Pet Care are independent (top-level leaf rows, not grouped with Dining)
    assert fixed_groups["Groceries"].has_nested_children is False
    assert fixed_groups["Pet Care"].has_nested_children is False

    # Discretionary has Dining (independent) and Housing (Home Improvement + Disc. Maintenance)
    disc_sec = nested.sections[1]
    disc_groups = {g.parent_group: g for g in disc_sec.groups}
    assert disc_groups["Dining"].has_nested_children is False
    assert disc_groups["Dining"].net_annual_usd == Decimal("3000.00")
    assert disc_groups["Housing"].net_annual_usd == Decimal("1800.00")
    assert disc_groups["Housing"].has_nested_children is True
    assert {c.row.expense_type for c in disc_groups["Housing"].children} == {
        "Home Improvement",
        "Home Maintenance",
    }

    # Exact cent reconciliation: Confirmed grand total == Fixed + Discretionary
    assert nested.total_net_annual_usd == summary_2025.by_eligibility["Confirmed"].net_annual_usd
    assert nested.total_net_annual_usd == Decimal("57900.00")

    # Default scope is Upper Bound (Fixed + Discretionary + Maybe)
    nested_ub = build_nested_annual_report(summary_2025)
    assert nested_ub.scope == "upper_bound"
    assert [s.eligible_expense for s in nested_ub.sections] == [
        EligibilityStatus.FIXED,
        EligibilityStatus.DISCRETIONARY,
        EligibilityStatus.MAYBE,
    ]
    assert nested_ub.total_net_annual_usd == Decimal("58400.00")

    # YoY nested report defaults to Upper Bound and rolls up parent groups across 2024 and 2025
    yoy = compute_yoy_comparison(txs, annualize_partial=False)
    nested_yoy_default = build_nested_yoy_report(yoy)
    assert nested_yoy_default.scope == "upper_bound"
    assert [s.eligible_expense for s in nested_yoy_default.sections] == [
        EligibilityStatus.FIXED,
        EligibilityStatus.DISCRETIONARY,
        EligibilityStatus.MAYBE,
    ]
    nested_yoy = build_nested_yoy_report(yoy, scope="confirmed")
    yoy_fixed = {g.parent_group: g for g in nested_yoy.sections[0].groups}
    # Fixed Housing: 2024 = $30,000 -> 2025 = $42,000 (+40%)
    assert yoy_fixed["Housing"].cells[2024].annual_usd == Decimal("30000.00")
    assert yoy_fixed["Housing"].cells[2025].annual_usd == Decimal("42000.00")
    assert yoy_fixed["Housing"].yoy_delta_pct == Decimal("0.4000")
    # Fixed Car: 2024 = $1,200 (Gas & Auto) -> 2025 = $2,400 (+100%)
    assert yoy_fixed["Car"].cells[2024].annual_usd == Decimal("1200.00")
    assert yoy_fixed["Car"].cells[2025].annual_usd == Decimal("2400.00")
    assert yoy_fixed["Car"].yoy_delta_pct == Decimal("1.0000")

    # Custom overrides persisted in SQLite + editor helper
    store = CentsibilityStore(db_path=tmp_path / "nested.db")
    store.save_category_group_overrides(
        [
            ExpenseCategoryGroupOverride(expense_type="Pet Care", parent_group="Family"),
            ExpenseCategoryGroupOverride(expense_type="HELOC", parent_group=""),
        ]
    )
    overrides = store.list_category_group_overrides()
    nested_custom = build_nested_annual_report(
        summary_2025, scope="confirmed", group_overrides=overrides
    )
    custom_fixed = {g.parent_group: g for g in nested_custom.sections[0].groups}
    assert "Family" in custom_fixed
    assert custom_fixed["Family"].net_annual_usd == Decimal("900.00")
    assert "HELOC" in custom_fixed
    assert custom_fixed["HELOC"].has_nested_children is False
    assert custom_fixed["Housing"].net_annual_usd == Decimal("38400.00")

    ed_rows, parent_opts = build_category_group_editor_data(
        ["Housing", "HELOC", "Pet Care", "Home Improvement"], overrides
    )
    assert "Family" in parent_opts
    by_cat = {r.expense_type: r for r in ed_rows}
    assert by_cat["Pet Care"].is_custom_override is True
    assert by_cat["Pet Care"].current_parent == "Family"
    assert by_cat["HELOC"].is_custom_override is True
    assert by_cat["HELOC"].current_parent == ""
    assert by_cat["Home Improvement"].current_parent == "Housing"
    assert by_cat["Home Improvement"].default_bucket is EligibilityStatus.DISCRETIONARY

    assert store.reset_category_group_overrides() == 2
    assert store.list_category_group_overrides() == {}

    # Exports include nested hierarchy while preserving 3 workbook sheets
    recon = compute_reconciliation_report(summary_2025, [], include_maybe=False)
    sum_csv = export_annual_summary_csv_bytes(summary_2025, recon, nested=nested).decode("utf-8")
    assert "Nested Category Report" in sum_csv
    assert "Home Services" in sum_csv
    assert "42000.00" in sum_csv

    yoy_csv = export_yoy_csv_bytes(yoy, nested=nested_yoy).decode("utf-8")
    assert "Nested_Group,Fixed,Housing" in yoy_csv
    assert "Nested_Subcategory,Fixed,Housing > Property Tax" in yoy_csv

    xlsx_bytes = export_expenses_workbook_bytes(
        summary=summary_2025,
        recon=recon,
        yoy=yoy,
        year_transactions=[t for t in txs if t.tax_year == 2025],
        nested_summary=nested,
        nested_yoy=nested_yoy,
    )
    wb = load_workbook(io.BytesIO(xlsx_bytes))
    assert wb.sheetnames == ["2025 Aggregate", "YoY Aggregate", "2025 Transactions"]

    # Idempotent TP Payment -> 3P Payment SQLite migration
    tp_db = tmp_path / "tp_mig.db"
    tp_store = CentsibilityStore(db_path=tp_db)
    tp_store.init_db()
    with sqlite3.connect(str(tp_db)) as conn:
        conn.execute(
            """
            INSERT INTO bank_transactions (
                id, tax_year, source_bank, account_name, account_kind, tx_date,
                description, withdrawals_usd, expense_type, eligible_expense,
                created_at, updated_at
            ) VALUES (
                'tp1', 2025, 'sfcu', 'Checking', 'bank', '2025-05-01',
                'ZELLE', '120.00', 'TP Payment', 'Maybe', '2025-05-01', '2025-05-01'
            )
            """
        )
        conn.commit()
    tp_store.init_db()
    migrated = tp_store.get_bank_transaction("tp1")
    assert migrated is not None and migrated.expense_type == "3P Payment"


def test_travel_and_shopping_nested_category_defaults() -> None:
    """Travel subcategories nest under Travel; Big Ticket Shopping nests under Shopping."""
    from centsibility.domain.expense_analyzer import (
        STARTER_EXPENSE_TYPES,
        build_nested_annual_report,
        default_bucket_for_category,
        default_parent_for_category,
    )

    for cat in (
        "Travel Dining",
        "Travel Transport",
        "Travel Entertainment",
        "Travel Shopping",
        "Travel Lodging",
        "Travel Groceries",
        "Big Ticket Shopping",
    ):
        assert cat in STARTER_EXPENSE_TYPES
        assert default_bucket_for_category(cat) is EligibilityStatus.DISCRETIONARY

    assert default_parent_for_category("Travel") == "Travel"
    assert default_parent_for_category("Travel Dining") == "Travel"
    assert default_parent_for_category("Travel Transport") == "Travel"
    assert default_parent_for_category("Travel Entertainment") == "Travel"
    assert default_parent_for_category("Travel Shopping") == "Travel"
    assert default_parent_for_category("Travel Lodging") == "Travel"
    assert default_parent_for_category("Travel Groceries") == "Travel"
    assert default_parent_for_category("Travel Insurance") == "Travel"
    assert default_parent_for_category("Dining") == ""
    assert default_parent_for_category("Transport") == ""
    assert default_parent_for_category("Shopping") == "Shopping"
    assert default_parent_for_category("Big Ticket Shopping") == "Shopping"

    txs = [
        _sample_tx(
            tx_id="tr_flight",
            tax_year=2025,
            withdrawals="1200.00",
            expense_type="Travel",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="tr_din",
            tax_year=2025,
            withdrawals="450.00",
            expense_type="Travel Dining",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="tr_trans",
            tax_year=2025,
            withdrawals="180.00",
            expense_type="Travel Transport",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="tr_ent",
            tax_year=2025,
            withdrawals="220.00",
            expense_type="Travel Entertainment",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="local_din",
            tax_year=2025,
            withdrawals="900.00",
            expense_type="Dining",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="local_trans",
            tax_year=2025,
            withdrawals="150.00",
            expense_type="Transport",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="shop_reg",
            tax_year=2025,
            withdrawals="800.00",
            expense_type="Shopping",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="shop_big",
            tax_year=2025,
            withdrawals="2400.00",
            expense_type="Big Ticket Shopping",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
    ]

    summary = compute_annual_expense_summary(txs, tax_year=2025)
    nested = build_nested_annual_report(summary, scope="confirmed")
    assert len(nested.sections) == 1
    disc_groups = {g.parent_group: g for g in nested.sections[0].groups}

    travel_grp = disc_groups["Travel"]
    assert travel_grp.has_nested_children is True
    assert travel_grp.net_annual_usd == Decimal("2050.00")
    assert {c.row.expense_type for c in travel_grp.children} == {
        "Travel",
        "Travel Dining",
        "Travel Transport",
        "Travel Entertainment",
    }

    shopping_grp = disc_groups["Shopping"]
    assert shopping_grp.has_nested_children is True
    assert shopping_grp.net_annual_usd == Decimal("3200.00")
    assert {c.row.expense_type for c in shopping_grp.children} == {
        "Shopping",
        "Big Ticket Shopping",
    }

    assert disc_groups["Dining"].has_nested_children is False
    assert disc_groups["Dining"].net_annual_usd == Decimal("900.00")
    assert disc_groups["Transport"].has_nested_children is False
    assert disc_groups["Transport"].net_annual_usd == Decimal("150.00")


def test_travel_trips_review_summary_and_db_reclassification(tmp_path: Path) -> None:
    """Trips CRUD, date-range query, candidate suggestions, and idempotent batch re-tagging."""
    from centsibility.domain.expense_analyzer import (
        append_trip_comment_tag,
        build_trip_review_report,
        summarize_travel_trips,
    )
    from centsibility.storage.models import TravelTrip

    with pytest.raises(ValueError, match="end_date"):
        TravelTrip(
            id="bad",
            name="Backwards",
            start_date=date(2025, 7, 10),
            end_date=date(2025, 7, 5),
        )

    assert append_trip_comment_tag("", "NYC Weekend") == "[Trip: NYC Weekend]"
    assert (
        append_trip_comment_tag("Dinner w/ friends [Trip: NYC Weekend]", "NYC Weekend")
        == "Dinner w/ friends [Trip: NYC Weekend]"
    )

    store = CentsibilityStore(db_path=tmp_path / "trips.db")
    trip = TravelTrip(
        id="trip_nyc",
        name="NYC Weekend",
        location="New York, NY",
        start_date=date(2025, 7, 3),
        end_date=date(2025, 7, 6),
        notes="July 4th trip",
    )
    store.upsert_travel_trip(trip)
    assert [t.id for t in store.list_travel_trips()] == ["trip_nyc"]

    txs = [
        # Pre-booked flight outside window, linked via [Trip: NYC Weekend] comment
        _sample_tx(
            tx_id="t_flight",
            tax_year=2025,
            tx_date=date(2025, 5, 10),
            desc="DELTA AIRLINES",
            withdrawals="620.00",
            expense_type="Travel",
            eligible=EligibilityStatus.DISCRETIONARY,
        ).model_copy(update={"comments": "[Trip: NYC Weekend]"}),
        # Hotel inside window already tagged Travel
        _sample_tx(
            tx_id="t_hotel",
            tax_year=2025,
            tx_date=date(2025, 7, 3),
            desc="MARRIOTT MANHATTAN",
            withdrawals="850.00",
            expense_type="Travel Lodging",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # High-confidence candidates inside window
        _sample_tx(
            tx_id="t_din",
            tax_year=2025,
            tx_date=date(2025, 7, 4),
            desc="KATZ DELICATESSEN",
            withdrawals="84.50",
            expense_type="Dining",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="t_uber",
            tax_year=2025,
            tx_date=date(2025, 7, 4),
            desc="UBER TRIP JFK",
            withdrawals="65.00",
            expense_type="Transport",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        _sample_tx(
            tx_id="t_museum",
            tax_year=2025,
            tx_date=date(2025, 7, 5),
            desc="MET MUSEUM",
            withdrawals="60.00",
            expense_type="Entertainment",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # Optional candidate inside window (unchecked by default)
        _sample_tx(
            tx_id="t_shop",
            tax_year=2025,
            tx_date=date(2025, 7, 5),
            desc="SOHO BOOKSTORE",
            withdrawals="42.00",
            expense_type="Shopping",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # Recurring fixed home bill during trip (hidden unless show_all=True)
        _sample_tx(
            tx_id="t_mort",
            tax_year=2025,
            tx_date=date(2025, 7, 4),
            desc="HOME MORTGAGE AUTOPAY",
            withdrawals="3500.00",
            expense_type="Housing",
            eligible=EligibilityStatus.FIXED,
        ),
        # Excluded transfer inside window (never shown)
        _sample_tx(
            tx_id="t_xfer",
            tax_year=2025,
            tx_date=date(2025, 7, 5),
            desc="ONLINE TRANSFER",
            withdrawals="500.00",
            expense_type="Transfer",
            eligible=EligibilityStatus.EXCLUDED,
        ),
        # Local dining outside trip window
        _sample_tx(
            tx_id="t_local_din",
            tax_year=2025,
            tx_date=date(2025, 7, 12),
            desc="LOCAL TACO SHOP",
            withdrawals="32.00",
            expense_type="Dining",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
    ]
    store.insert_bank_transactions(txs)

    # Date-range query filters cleanly
    range_rows, range_cnt, range_wdr, _, _ = store.query_bank_transactions(
        date_from=date(2025, 7, 3),
        date_to=date(2025, 7, 6),
    )
    assert range_cnt == 7
    assert {r.id for r in range_rows} == {
        "t_hotel",
        "t_din",
        "t_uber",
        "t_museum",
        "t_shop",
        "t_mort",
        "t_xfer",
    }
    assert range_wdr == Decimal("5101.50")

    all_stored = store.list_bank_transactions(include_split_parents=False)
    summaries = summarize_travel_trips([trip], all_stored)
    assert len(summaries) == 1
    s = summaries[0]
    assert s.days_count == 4
    # Strictly only rows explicitly tagged [Trip: NYC Weekend] are counted (not untagged hotel!)
    assert s.travel_tagged_count == 1  # pre-booked flight with [Trip: NYC Weekend] only
    assert s.travel_tagged_net_usd == Decimal("620.00")
    assert s.pending_candidate_count == 4  # untagged Hotel + Dining + Transport + Entertainment
    assert s.pending_candidate_usd == Decimal("1059.50")
    assert s.optional_candidate_count == 1  # Shopping

    # Trip-tag DB filter returns ONLY explicitly tagged transactions
    tagged_rows, tagged_cnt, _, _, _ = store.query_bank_transactions(
        trip_tag="[Trip: NYC Weekend]"
    )
    assert tagged_cnt == 1
    assert [r.id for r in tagged_rows] == ["t_flight"]

    review = build_trip_review_report(trip, all_stored, show_all=False)
    assert review.hidden_recurring_count == 1
    assert review.preselected_count == 4
    by_id = {c.tx.id: c for c in review.candidates}
    assert set(by_id.keys()) == {"t_hotel", "t_din", "t_uber", "t_museum", "t_shop"}
    assert by_id["t_hotel"].suggested_expense_type == "Travel Lodging"
    assert by_id["t_hotel"].preselect is True
    assert by_id["t_din"].suggested_expense_type == "Travel Dining"
    assert by_id["t_din"].preselect is True
    assert by_id["t_uber"].suggested_expense_type == "Travel Transport"
    assert by_id["t_uber"].preselect is True
    assert by_id["t_museum"].suggested_expense_type == "Travel Entertainment"
    assert by_id["t_museum"].preselect is True
    assert by_id["t_shop"].suggested_expense_type == "Travel Shopping"
    assert by_id["t_shop"].preselect is False

    review_all = build_trip_review_report(trip, all_stored, show_all=True)
    assert review_all.hidden_recurring_count == 0
    assert "t_mort" in {c.tx.id for c in review_all.candidates}

    # Apply batch reclassifications + tag to trip
    changed = store.apply_trip_reclassifications(
        [
            ("t_hotel", "Travel Lodging", EligibilityStatus.DISCRETIONARY),
            ("t_din", "Travel Dining", EligibilityStatus.DISCRETIONARY),
            ("t_uber", "Travel Transport", EligibilityStatus.DISCRETIONARY),
            ("t_museum", "Travel Entertainment", EligibilityStatus.DISCRETIONARY),
        ],
        trip_name_tag=trip.name,
    )
    assert changed == 4

    din_after = store.get_bank_transaction("t_din")
    assert din_after is not None
    assert din_after.expense_type == "Travel Dining"
    assert din_after.is_manual_override is True
    assert "[Trip: NYC Weekend]" in din_after.comments

    # After applying, summary reflects all 5 tagged rows and 0 pending candidates
    all_after = store.list_bank_transactions(include_split_parents=False)
    s_after = summarize_travel_trips([trip], all_after)[0]
    assert s_after.travel_tagged_count == 5
    assert s_after.travel_tagged_net_usd == Decimal("1679.50")
    assert s_after.pending_candidate_count == 0

    # Untagging removes a row from trip membership without deleting the transaction
    assert store.untag_transaction_from_trip("t_museum", trip.name) is True
    after_untag = store.list_bank_transactions(include_split_parents=False)
    s_untag = summarize_travel_trips([trip], after_untag)[0]
    assert s_untag.travel_tagged_count == 4
    assert s_untag.travel_tagged_net_usd == Decimal("1619.50")
    # Remaining untagged on-trip rows are optional (not pending) once on-trip rows are tagged
    assert s_untag.pending_candidate_count == 0
    assert s_untag.pending_candidate_usd == Decimal("0.00")
    assert s_untag.optional_candidate_count == 2

    # Renaming updates [Trip: ...] comment tags across all 4 remaining tagged rows
    assert store.rename_trip_comment_tags("NYC Weekend", "NYC July 4") == 4
    renamed_rows, renamed_cnt, _, _, _ = store.query_bank_transactions(
        trip_tag="[Trip: NYC July 4]"
    )
    assert renamed_cnt == 4
    assert {r.id for r in renamed_rows} == {"t_flight", "t_hotel", "t_din", "t_uber"}

    assert store.delete_travel_trip("trip_nyc") is True
    assert store.list_travel_trips() == []
    # Transactions remain untouched after deleting trip
    assert store.get_bank_transaction("t_din") is not None


def test_categorization_rule_amount_bounds_and_migration(tmp_path: Path) -> None:
    """Exact and ranged Min/Max Amount rules match accurately and migrate cleanly in SQLite."""
    from centsibility.domain.expense_analyzer import (
        apply_rules_to_transaction,
        build_starter_rules,
    )
    from centsibility.storage.models import CategorizationRule, RuleDirection

    # Validation rejects max < min
    with pytest.raises(ValueError, match="max_amount_usd"):
        CategorizationRule(
            id="bad_amt",
            name="Bad Range",
            priority=40,
            direction=RuleDirection.WITHDRAWAL,
            pattern="PAYPAL",
            min_amount_usd=Decimal("200.00"),
            max_amount_usd=Decimal("150.00"),
            expense_type="Home Services",
            eligible_expense=EligibilityStatus.FIXED,
        )

    paypal_exact = CategorizationRule(
        id="pp_home",
        name="PayPal Home Service ($150)",
        priority=40,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="PAYPAL",
        min_amount_usd=Decimal("150.00"),
        max_amount_usd=Decimal("150.00"),
        expense_type="Home Services",
        eligible_expense=EligibilityStatus.FIXED,
    )
    paypal_range = CategorizationRule(
        id="pp_range",
        name="PayPal Gardener ($80-$95)",
        priority=41,
        account_kind=AccountKind.BANK,
        direction=RuleDirection.WITHDRAWAL,
        pattern="PAYPAL",
        min_amount_usd=Decimal("80.00"),
        max_amount_usd=Decimal("95.00"),
        expense_type="Home Maintenance",
        eligible_expense=EligibilityStatus.FIXED,
    )
    rules = [paypal_exact, paypal_range, *build_starter_rules()]

    tx_150 = _sample_tx(
        tx_id="pp1",
        desc="PAYPAL INST XFER",
        withdrawals="150.00",
        expense_type="",
        eligible=EligibilityStatus.UNREVIEWED,
    )
    tx_85 = _sample_tx(
        tx_id="pp2",
        desc="PAYPAL INST XFER",
        withdrawals="85.00",
        expense_type="",
        eligible=EligibilityStatus.UNREVIEWED,
    )
    tx_42 = _sample_tx(
        tx_id="pp3",
        desc="PAYPAL INST XFER",
        withdrawals="42.00",
        expense_type="",
        eligible=EligibilityStatus.UNREVIEWED,
    )

    tagged_150, r1 = apply_rules_to_transaction(tx_150, rules)
    tagged_85, r2 = apply_rules_to_transaction(tx_85, rules)
    tagged_42, r3 = apply_rules_to_transaction(tx_42, rules)

    assert r1 is not None and r1.id == "pp_home"
    assert tagged_150.expense_type == "Home Services"
    assert tagged_150.eligible_expense is EligibilityStatus.FIXED

    assert r2 is not None and r2.id == "pp_range"
    assert tagged_85.expense_type == "Home Maintenance"

    assert r3 is not None and r3.expense_type == "3P Payment"
    assert tagged_42.expense_type == "3P Payment"
    assert tagged_42.eligible_expense is EligibilityStatus.MAYBE

    # Verify idempotent SQLite ALTER TABLE migration on legacy DB lacking min/max amount columns
    import sqlite3

    mig_db = tmp_path / "legacy_rules.db"
    with sqlite3.connect(str(mig_db)) as conn:
        conn.execute(
            """
            CREATE TABLE categorization_rules (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 100,
                source_bank TEXT,
                account_kind TEXT,
                direction TEXT NOT NULL DEFAULT 'both',
                match_mode TEXT NOT NULL DEFAULT 'contains',
                pattern TEXT NOT NULL,
                match_issuer_category INTEGER NOT NULL DEFAULT 0,
                expense_type TEXT,
                eligible_expense TEXT,
                deposit_type TEXT,
                eligible_deposit TEXT,
                is_cc_autopay_rule INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()

    store = CentsibilityStore(db_path=mig_db)
    store.upsert_categorization_rule(paypal_exact)
    loaded = store.get_categorization_rule("pp_home")
    assert loaded is not None
    assert loaded.min_amount_usd == Decimal("150.00")
    assert loaded.max_amount_usd == Decimal("150.00")

    # Amount-scoped rule is NOT treated as a blanket catch-all rule in find_similar_transactions
    store.insert_bank_transactions([tx_150, tx_42])
    sim = store.find_similar_transactions(
        pattern="PAYPAL",
        is_withdrawal=True,
        exclude_tx_ids={"pp1"},
        target_expense_type="Shopping",
        target_eligible_expense=EligibilityStatus.DISCRETIONARY,
    )
    assert sim["existing_rule_id"] is None


def test_trip_prebooked_flights_hotels_lookback_and_search() -> None:
    """Pre-booked flights/Airbnbs/late charges surface with timing & disappear once tagged."""
    from centsibility.domain.expense_analyzer import build_trip_review_report
    from centsibility.storage.models import TravelTrip

    trip_japan = TravelTrip(
        id="tr_jp",
        name="Japan 2026",
        location="Tokyo, Japan",
        start_date=date(2026, 4, 10),
        end_date=date(2026, 4, 20),
    )
    trip_other = TravelTrip(
        id="tr_nyc",
        name="NYC May",
        location="New York, NY",
        start_date=date(2026, 5, 15),
        end_date=date(2026, 5, 18),
    )

    txs = [
        # Booked 4 months before trip: ANA flight (General category, airline keyword)
        _sample_tx(
            tx_id="jp_flight",
            tx_date=date(2025, 12, 5),
            desc="ALL NIPPON AIRWAYS SFO-HND",
            withdrawals="1850.00",
            expense_type="General",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # Booked 2 months before trip: Airbnb (lodging keyword -> suggests Travel Lodging)
        _sample_tx(
            tx_id="jp_airbnb",
            tx_date=date(2026, 2, 10),
            desc="AIRBNB * HMK492",
            withdrawals="1200.00",
            expense_type="Travel",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # Booked 9 months before trip (only visible at 365d lookback, not 180d)
        _sample_tx(
            tx_id="jp_early_hotel",
            tx_date=date(2025, 7, 15),
            desc="PARK HYATT TOKYO",
            withdrawals="900.00",
            expense_type="Travel",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # Late-posting car rental toll 4 days after trip end
        _sample_tx(
            tx_id="jp_late_rental",
            tx_date=date(2026, 4, 24),
            desc="HERTZ TOLL CHARGE",
            withdrawals="28.50",
            expense_type="Transport",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # Destination token match (teamLab Tokyo tickets categorized as Entertainment)
        _sample_tx(
            tx_id="jp_dest_match",
            tx_date=date(2026, 3, 1),
            desc="TEAMLAB PLANETS TOKYO",
            withdrawals="85.00",
            expense_type="Entertainment",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # Unrelated local merchant (only visible via explicit search)
        _sample_tx(
            tx_id="jp_custom_tour",
            tx_date=date(2026, 3, 15),
            desc="SORA PRIVATE GUIDE CO",
            withdrawals="240.00",
            expense_type="General",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
        # Already tagged to another trip -> must NOT appear for Japan 2026
        _sample_tx(
            tx_id="nyc_flight",
            tx_date=date(2026, 3, 20),
            desc="DELTA AIR LINES",
            withdrawals="410.00",
            expense_type="Travel",
            eligible=EligibilityStatus.DISCRETIONARY,
        ).model_copy(update={"comments": "[Trip: NYC May]"}),
        # Unrelated local grocery purchase -> must NOT appear automatically
        _sample_tx(
            tx_id="local_groc",
            tx_date=date(2026, 3, 12),
            desc="TRADER JOES #104",
            withdrawals="95.00",
            expense_type="Groceries",
            eligible=EligibilityStatus.FIXED,
        ),
    ]

    # Default 180-day lookback
    rep_180 = build_trip_review_report(trip_japan, txs, lookback_days=180)
    by_id = {p.tx.id: p for p in rep_180.prebooked_candidates}
    assert set(by_id.keys()) == {"jp_flight", "jp_airbnb", "jp_late_rental", "jp_dest_match"}
    assert "nyc_flight" not in by_id
    assert "local_groc" not in by_id
    assert "jp_early_hotel" not in by_id

    assert by_id["jp_airbnb"].suggested_expense_type == "Travel Lodging"
    assert by_id["jp_airbnb"].timing_label == "59 days before trip"
    assert by_id["jp_late_rental"].suggested_expense_type == "Travel Transport"
    assert by_id["jp_late_rental"].timing_label == "4 days after trip"
    assert by_id["jp_dest_match"].suggested_expense_type == "Travel Entertainment"
    assert by_id["jp_dest_match"].match_reason == "Matches 'Tokyo'"
    assert by_id["jp_flight"].suggested_expense_type == "Travel"

    # 365-day lookback surfaces the 9-month-early Park Hyatt booking
    rep_365 = build_trip_review_report(trip_japan, txs, lookback_days=365)
    assert "jp_early_hotel" in {p.tx.id for p in rep_365.prebooked_candidates}

    # Explicit merchant search finds even non-travel-keyword bookings
    rep_search = build_trip_review_report(
        trip_japan, txs, lookback_days=180, prebooked_search="SORA PRIVATE"
    )
    assert [p.tx.id for p in rep_search.prebooked_candidates] == ["jp_custom_tour"]

    # Confirm nyc_flight still belongs to trip_other and isn't duplicated
    rep_other = build_trip_review_report(trip_other, txs, lookback_days=180)
    assert [t.id for t in rep_other.already_travel_txs] == ["nyc_flight"]
    assert "nyc_flight" not in {p.tx.id for p in rep_other.prebooked_candidates}


def test_arbitrary_depth_category_tree_rollups_cycles_and_exports(tmp_path: Path) -> None:
    """Arbitrary-depth category trees roll up recursively within Spend Type and block cycles."""
    from centsibility.domain.expense_analyzer import (
        build_category_tree,
        get_category_subtree_keys,
        validate_category_parent_map,
    )
    from centsibility.storage.models import (
        CategorizationRule,
        ExpenseCategoryConfig,
        RuleDirection,
    )

    store = CentsibilityStore(db_path=tmp_path / "tree.db")
    # Build 4-level Fixed subtree: Housing -> Home Maintenance -> Outdoor -> Landscaping
    store.create_expense_category(
        name="Outdoor", parent_key="home maintenance", default_bucket=EligibilityStatus.FIXED
    )
    store.create_expense_category(
        name="Landscaping", parent_key="outdoor", default_bucket=EligibilityStatus.FIXED
    )
    store.create_expense_category(
        name="Plumbing", parent_key="home maintenance", default_bucket=EligibilityStatus.FIXED
    )
    # Deep Travel subtree: Travel -> Japan 2025 -> Ramen
    store.create_expense_category(
        name="Japan 2025", parent_key="travel", default_bucket=EligibilityStatus.DISCRETIONARY
    )
    store.create_expense_category(
        name="Ramen", parent_key="japan 2025", default_bucket=EligibilityStatus.DISCRETIONARY
    )

    configs = store.list_expense_categories()
    _, flat_nodes, by_key = build_category_tree([], category_configs=configs)
    assert by_key["housing"].depth == 0
    assert by_key["home maintenance"].depth == 1
    assert by_key["outdoor"].depth == 2
    assert by_key["landscaping"].depth == 3
    assert by_key["landscaping"].path == ("Housing", "Home Maintenance", "Outdoor", "Landscaping")

    # Parent subtree keys include self + all descendants at every depth
    housing_subtree = get_category_subtree_keys("Housing", by_key)
    assert {"housing", "home maintenance", "outdoor", "landscaping", "plumbing"} <= housing_subtree
    assert "groceries" not in housing_subtree

    # Cycle detection blocks self-parenting and multi-hop cycles
    with pytest.raises(ValueError, match="Circular category nesting"):
        validate_category_parent_map({"a": "b", "b": "c", "c": "a"})
    with pytest.raises(ValueError, match="Circular category nesting"):
        store.update_expense_category(
            old_key="housing",
            new_name="Housing",
            parent_key="landscaping",
            default_bucket=EligibilityStatus.FIXED,
        )

    # Transactions tagged at root, intermediate, AND deep leaf levels
    txs = [
        _sample_tx(
            tx_id="t24_land",
            tx_date=date(2024, 5, 1),
            desc="GREEN THUMB",
            withdrawals="600.00",
            expense_type="Landscaping",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="t25_h",
            tx_date=date(2025, 1, 1),
            desc="MORTGAGE",
            withdrawals="20000.00",
            expense_type="Housing",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="t25_hm",
            tx_date=date(2025, 2, 1),
            desc="HANDYMAN",
            withdrawals="500.00",
            expense_type="Home Maintenance",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="t25_land",
            tx_date=date(2025, 3, 1),
            desc="GREEN THUMB",
            withdrawals="1200.00",
            expense_type="Landscaping",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="t25_plumb",
            tx_date=date(2025, 4, 1),
            desc="ROTO ROOTER",
            withdrawals="300.00",
            expense_type="Plumbing",
            eligible=EligibilityStatus.FIXED,
        ),
        _sample_tx(
            tx_id="t25_ramen",
            tx_date=date(2025, 6, 1),
            desc="ICHIRAN TOKYO",
            withdrawals="85.00",
            expense_type="Ramen",
            eligible=EligibilityStatus.DISCRETIONARY,
        ),
    ]

    summary_2025 = compute_annual_expense_summary(txs, tax_year=2025)
    nested = build_nested_annual_report(
        summary_2025, scope="confirmed", category_configs=configs
    )
    assert nested.total_net_annual_usd == Decimal("22085.00")

    fixed_sec = nested.sections[0]
    assert fixed_sec.eligible_expense is EligibilityStatus.FIXED
    housing = {g.parent_group: g for g in fixed_sec.groups}["Housing"]
    assert housing.net_annual_usd == Decimal("22000.00")
    assert housing.has_nested_children is True

    by_label = {(n.depth, n.parent_group, n.is_direct_self): n for n in fixed_sec.flattened_nodes}
    assert by_label[(0, "Housing", False)].net_annual_usd == Decimal("22000.00")
    assert by_label[(1, "Housing", True)].net_annual_usd == Decimal("20000.00")
    assert by_label[(1, "Home Maintenance", False)].net_annual_usd == Decimal("2000.00")
    assert by_label[(2, "Home Maintenance", True)].net_annual_usd == Decimal("500.00")
    assert by_label[(2, "Outdoor", False)].net_annual_usd == Decimal("1200.00")
    assert by_label[(3, "Landscaping", False)].net_annual_usd == Decimal("1200.00")
    assert by_label[(2, "Plumbing", False)].net_annual_usd == Decimal("300.00")

    # YoY multi-level rollup reconciles across 2024 and 2025
    yoy = compute_yoy_comparison(txs, annualize_partial=False)
    nested_yoy = build_nested_yoy_report(yoy, scope="confirmed", category_configs=configs)
    yoy_fixed_by_path = {n.path: n for n in nested_yoy.sections[0].flattened_nodes}
    assert yoy_fixed_by_path[("Housing",)].cells[2024].annual_usd == Decimal("600.00")
    assert yoy_fixed_by_path[("Housing",)].cells[2025].annual_usd == Decimal("22000.00")
    assert yoy_fixed_by_path[("Housing", "Home Maintenance", "Outdoor")].cells[2025].annual_usd == (
        Decimal("1200.00")
    )

    # CSV and Excel exports include the deep paths
    recon = compute_reconciliation_report(summary_2025, [], include_maybe=False)
    sum_csv = export_annual_summary_csv_bytes(summary_2025, recon, nested=nested).decode("utf-8")
    assert "Housing > Home Maintenance > Outdoor,Landscaping" in sum_csv
    yoy_csv = export_yoy_csv_bytes(yoy, nested=nested_yoy).decode("utf-8")
    assert "Housing > Home Maintenance > Outdoor > Landscaping" in yoy_csv

    # Custom default bucket override applies in rule engine
    custom_buckets = {"ramen": EligibilityStatus.FIXED}
    rule = CategorizationRule(
        id="r_ramen",
        name="Ramen",
        priority=50,
        direction=RuleDirection.WITHDRAWAL,
        pattern="ICHIRAN",
        expense_type="Ramen",
        eligible_expense=None,
    )
    unrev = _sample_tx(
        tx_id="t_unrev",
        tx_date=date(2025, 7, 1),
        desc="ICHIRAN SHIBUYA",
        withdrawals="25.00",
        expense_type="",
        eligible=EligibilityStatus.UNREVIEWED,
    )
    tagged, matched = apply_rules_to_transaction(
        unrev, [rule], bucket_overrides=custom_buckets
    )
    assert matched is not None
    assert tagged.expense_type == "Ramen"
    assert tagged.eligible_expense is EligibilityStatus.FIXED

    # Defensive cycle-breaking on corrupted ExpenseCategoryConfig records
    corrupted = {
        "alpha": ExpenseCategoryConfig(category_key="alpha", name="Alpha", parent_key="beta"),
        "beta": ExpenseCategoryConfig(category_key="beta", name="Beta", parent_key="alpha"),
    }
    _, _, safe_by_key = build_category_tree(["Alpha", "Beta"], category_configs=corrupted)
    assert "alpha" in safe_by_key and "beta" in safe_by_key
