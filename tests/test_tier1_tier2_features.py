"""Tests for Tier 1 & Tier 2 Cash Flow features + consistent UI terminology."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from centsibility.domain.expenses.budget_pacing import (
    BUCKET_KEY_FLEXIBLE,
    build_cash_flow_sankey,
    compute_budget_pacing,
)
from centsibility.domain.expenses.merchants import clean_merchant_name, merge_tags, normalize_tags
from centsibility.domain.expenses.recurring import detect_recurring_series
from centsibility.domain.expenses.reporting import compute_annual_expense_summary
from centsibility.domain.expenses.rules import apply_rules_to_transaction, expand_rule_auto_split
from centsibility.ingestion.bank_csv import is_ofx_payload, parse_ofx_statement_text
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    AccountKind,
    BankTransaction,
    CategorizationRule,
    EligibilityStatus,
    MonthlyBudgetTarget,
)
from tests._helpers import make_authenticated_client


def test_merchant_normalization_and_tag_helpers() -> None:
    assert clean_merchant_name("POS DEBIT VISA CHECK CARD 4821 TRADER JOE S #123") == "Trader Joe's"
    assert clean_merchant_name("AMZN Mktp US*2K4L981") == "Amazon"
    assert clean_merchant_name("COSTCO WHSE #0421 SAN JOSE CA 95131") == "Costco"
    assert normalize_tags("#Tax-Deductible, reimbursable  #TAX-DEDUCTIBLE") == (
        "tax-deductible",
        "reimbursable",
    )
    assert merge_tags("reimbursable", "#tax, reimbursable") == "reimbursable,tax"


def test_rule_merchant_tags_and_auto_split() -> None:
    tx = BankTransaction(
        id="t1",
        tax_year=2026,
        source_bank="chase_card",
        account_name="Sapphire",
        account_kind=AccountKind.CREDIT_CARD,
        tx_date=date(2026, 3, 10),
        description="TARGET T-1234 SAN JOSE CA",
        withdrawals_usd=Decimal("100.00"),
    )
    rule = CategorizationRule(
        id="r1",
        name="Target Split",
        priority=10,
        pattern="TARGET",
        expense_type="Shopping",
        set_merchant="Target",
        add_tags="household, shared",
        split_spec_json='[{"category":"Groceries","pct":60},{"category":"Shopping","pct":40}]',
    )
    updated, matched = apply_rules_to_transaction(tx, [rule])
    assert matched is not None
    assert updated.display_merchant == "Target"
    assert updated.tags == "household,shared"
    parts = expand_rule_auto_split(updated, rule)
    assert len(parts) == 2
    assert parts[0][0] == Decimal("60.00")
    assert parts[0][1] == "Groceries"
    assert parts[1][0] == Decimal("40.00")
    assert parts[1][1] == "Shopping"


def test_recurring_detection_and_price_creep() -> None:
    txs = [
        BankTransaction(
            id=f"nf_{m}",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, m, 5),
            description="NETFLIX.COM",
            withdrawals_usd=Decimal("15.49") if m < 4 else Decimal("17.99"),
            expense_type="Subscriptions",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        )
        for m in range(1, 5)
    ]
    # Add a stale Nov 2025 dining cluster (4 visits in one month, never visited again in 2026)
    txs.extend(
        [
            BankTransaction(
                id=f"din_{d}",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 11, d),
                description="LOCAL RAMEN SHOP",
                withdrawals_usd=amt,
                expense_type="Dining",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            )
            for d, amt in [
                (2, Decimal("32.50")),
                (9, Decimal("54.00")),
                (17, Decimal("28.75")),
                (26, Decimal("61.20")),
            ]
        ]
    )
    report = detect_recurring_series(txs, as_of_date=date(2026, 4, 20))
    assert len(report.series) == 1
    s = report.series[0]
    assert s.merchant == "Netflix"
    assert s.cadence == "monthly"
    assert s.has_price_creep is True
    assert s.is_upcoming_30d is True
    assert s.estimated_annual_usd == Decimal("215.88")


def test_ofx_parser_v1_sgml_and_v2_xml() -> None:
    ofx_xml = (
        "<OFX><BANKMSGSRSV1><STMTTRNRS><STMTRS><BANKACCTFROM><ACCTID>99887766</ACCTID>"
        "</BANKACCTFROM><BANKTRANLIST>"
        "<STMTTRN><TRNTYPE>DEBIT</TRNTYPE><DTPOSTED>20260301</DTPOSTED>"
        "<TRNAMT>-45.25</TRNAMT><NAME>TRADER JOES #101</NAME><MEMO>Groceries</MEMO></STMTTRN>"
        "<STMTTRN><TRNTYPE>CREDIT</TRNTYPE><DTPOSTED>20260302</DTPOSTED>"
        "<TRNAMT>2500.00</TRNAMT><NAME>ACME PAYROLL</NAME></STMTTRN>"
        "</BANKTRANLIST></STMTRS></STMTTRNRS></BANKMSGSRSV1></OFX>"
    )
    assert is_ofx_payload(ofx_xml, "statement.ofx")
    parsed = parse_ofx_statement_text(ofx_xml)
    assert len(parsed.transactions) == 2
    assert parsed.transactions[0].account_name == "Account ••••7766"
    assert parsed.transactions[0].withdrawals_usd == Decimal("45.25")
    assert parsed.transactions[1].deposits_usd == Decimal("2500.00")


def test_budget_pacing_and_sankey_diagram() -> None:
    txs = [
        BankTransaction(
            id="bp1",
            tax_year=2026,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 1, 10),
            description="DINING JAN",
            withdrawals_usd=Decimal("300.00"),
            expense_type="Dining",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="bp2",
            tax_year=2026,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 2, 10),
            description="DINING FEB",
            withdrawals_usd=Decimal("450.00"),
            expense_type="Dining",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="bp3",
            tax_year=2026,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 2, 1),
            description="PAYROLL",
            deposits_usd=Decimal("5000.00"),
            deposit_type="Paycheck",
        ),
    ]
    targets = [
        MonthlyBudgetTarget(
            category_key=BUCKET_KEY_FLEXIBLE,
            label="Flexible",
            monthly_target_usd=Decimal("500.00"),
            rollover_enabled=True,
        )
    ]
    pacing = compute_budget_pacing(txs, targets, tax_year=2026, month=2)
    assert pacing.rows[0].month_actual_usd == Decimal("450.00")
    assert pacing.rows[0].ytd_rollover_balance_usd == Decimal("250.00")

    summary = compute_annual_expense_summary(txs, tax_year=2026)
    sankey = build_cash_flow_sankey(summary)
    assert sankey is not None
    assert len(sankey.nodes) >= 3
    assert len(sankey.links) >= 2

    # 7 skewed categories must never overlap vertically in the right column
    skewed_cats = [
        ("Housing", Decimal("64314.74"), EligibilityStatus.FIXED),
        ("Shopping", Decimal("20679.30"), EligibilityStatus.DISCRETIONARY),
        ("Travel", Decimal("16753.99"), EligibilityStatus.DISCRETIONARY),
        ("Utilities", Decimal("15359.32"), EligibilityStatus.FIXED),
        ("General", Decimal("9150.76"), EligibilityStatus.DISCRETIONARY),
        ("Dining", Decimal("7805.00"), EligibilityStatus.DISCRETIONARY),
        ("Groceries", Decimal("5242.98"), EligibilityStatus.FIXED),
    ]
    skewed_txs = [
        BankTransaction(
            id=f"sk_{i}",
            tax_year=2026,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2026, 3, i + 1),
            description=name.upper(),
            withdrawals_usd=amt,
            expense_type=name,
            eligible_expense=bucket,
        )
        for i, (name, amt, bucket) in enumerate(skewed_cats)
    ]
    skewed_sankey = build_cash_flow_sankey(
        compute_annual_expense_summary(skewed_txs, tax_year=2026)
    )
    assert skewed_sankey is not None
    right_nodes = [n for n in skewed_sankey.nodes if n.label_anchor == "start"]
    assert len(right_nodes) == 7
    centers = [n.y + n.height / 2.0 for n in right_nodes]
    for a, b in zip(centers, centers[1:], strict=False):
        assert b - a >= 30.0
    assert right_nodes[-1].y + right_nodes[-1].height + 12.0 <= skewed_sankey.height


def test_tier1_and_tier2_ui_end_to_end(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client, db_path, csrf = make_authenticated_client(
        monkeypatch, tmp_path, csrf_path="/expenses/transactions"
    )
    store = CentsibilityStore(db_path=db_path)
    store.insert_bank_transactions(
        [
            BankTransaction(
                id=f"u_{m}",
                tax_year=2026,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, m, 10),
                description="NETFLIX.COM",
                withdrawals_usd=Decimal("15.49") if m < 4 else Decimal("18.49"),
                expense_type="Subscriptions",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
                tags="streaming",
            )
            for m in range(1, 5)
        ]
    )

    # 1. Transactions page: normalized merchant, #tag filter, privacy/dark controls, strict CSP
    tx_resp = client.get("/expenses/transactions?year=2026&tag=streaming")
    assert tx_resp.status_code == 200
    assert "style=" not in tx_resp.text.lower()
    assert "onclick=" not in tx_resp.text.lower()
    assert "Netflix" in tx_resp.text
    assert "#streaming" in tx_resp.text
    assert "privacy-toggle-btn" in tx_resp.text
    assert "theme-toggle-btn" in tx_resp.text

    # 2. Recurring page renders detected series & inline Price Trend column (no top banner)
    rec_resp = client.get("/expenses/recurring")
    assert rec_resp.status_code == 200
    assert "style=" not in rec_resp.text.lower()
    assert "Netflix" in rec_resp.text
    assert "Price Trend" in rec_resp.text
    assert "Price-Creep Detected" not in rec_resp.text

    # 3. Flex Budget target save + Spending Overview pacing bar
    save_tgt = client.post(
        "/expenses/budget-targets/save",
        data={
            "csrf_token": csrf,
            "year": "2026",
            "category_key": "__flexible__",
            "monthly_target_usd": "100.00",
            "rollover_enabled": "true",
        },
        follow_redirects=True,
    )
    assert save_tgt.status_code == 200
    assert "style=" not in save_tgt.text.lower()
    assert "Flex Budget" in save_tgt.text
    assert "Rollover" in save_tgt.text

    # 4. Annual Report: clickable Sankey, streamlined Spend Bucket Summary & MoM chart
    sum_resp = client.get("/expenses/summary?year=2026&mom_cat=Subscriptions")
    assert sum_resp.status_code == 200
    assert "style=" not in sum_resp.text.lower()
    assert "Cash Flow Diagram (2026)" in sum_resp.text
    assert "sankey-node-link" in sum_resp.text
    assert sum_resp.text.index('id="monthly-mom"') < sum_resp.text.index('id="nested-categories"')
    bucket_section = sum_resp.text.split('id="spend-type-summary"')[1].split("</details>")[0]
    assert "Gross Outflows" not in bucket_section
    assert "MoM Chart Category" in sum_resp.text
    assert "Subscriptions · MoM %" in sum_resp.text

    # Multi-category selection on Monthly Trends (distinct colors + amounts)
    multi_resp = client.get("/expenses/summary?year=2026&mom_cat=Subscriptions&mom_cat=Dining")
    assert multi_resp.status_code == 200
    assert "style=" not in multi_resp.text.lower()
    assert "Subscriptions + Dining · MoM %" in multi_resp.text
    assert "2 selected" in multi_resp.text
    assert "2 selecteds" not in multi_resp.text
    assert "mom-swatch-0" in multi_resp.text
    assert "mom-swatch-1" in multi_resp.text
    assert "mom-series-0" in multi_resp.text
    assert "mom-bar-val" in multi_resp.text

    # 5. Statement Balance Reconciliation save on Import & Rules
    rec_save = client.post(
        "/expenses/reconciliations/save",
        data={
            "csrf_token": csrf,
            "tax_year": "2026",
            "month": "4",
            "account_key": "chase_card|Sapphire",
            "statement_ending_balance_usd": "1234.56",
            "notes": "Matched PDF",
        },
        follow_redirects=True,
    )
    assert rec_save.status_code == 200
    assert "style=" not in rec_save.text.lower()
    assert "$1,234.56" in rec_save.text

    # 6. Dismiss & restore a recurring bill on /expenses/recurring
    dismiss_resp = client.post(
        "/expenses/recurring/dismiss",
        data={"csrf_token": csrf, "merchant": "Netflix"},
        follow_redirects=True,
    )
    assert dismiss_resp.status_code == 200
    assert "style=" not in dismiss_resp.text.lower()
    assert "Dismissed (Not Recurring)" in dismiss_resp.text
    assert 'id="all-recurring"' not in dismiss_resp.text

    restore_resp = client.post(
        "/expenses/recurring/restore",
        data={"csrf_token": csrf, "merchant_key": "netflix", "merchant_label": "Netflix"},
        follow_redirects=True,
    )
    assert restore_resp.status_code == 200
    assert "style=" not in restore_resp.text.lower()
    assert 'id="all-recurring"' in restore_resp.text
    assert "Netflix" in restore_resp.text


def test_recurring_filters_incidental_and_detects_annual_fee_step_change() -> None:
    txs = [
        # False positive: SFO Airport Parking in Travel twice, ~1 year apart (even exact date!)
        BankTransaction(
            id="sfo_1",
            tax_year=2025,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2025, 7, 21),
            description="60774 - SFO PARKING IT-A",
            withdrawals_usd=Decimal("8.00"),
            expense_type="Travel",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="sfo_2",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 7, 21),
            description="60774 - SFO PARKING IT-A",
            withdrawals_usd=Decimal("8.00"),
            expense_type="Travel",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        # False negative fix: Annual CC fee jumping $550 -> $795 (even in Travel category)
        BankTransaction(
            id="fee_1",
            tax_year=2025,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2025, 7, 1),
            description="ANNUAL MEMBERSHIP FEE",
            withdrawals_usd=Decimal("550.00"),
            expense_type="Travel",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="fee_2",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 7, 1),
            description="ANNUAL MEMBERSHIP FEE",
            withdrawals_usd=Decimal("795.00"),
            expense_type="Travel",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        # 3-year annual fee with latest step-up: $95, $95, $150 (in General)
        BankTransaction(
            id="fee3_1",
            tax_year=2024,
            source_bank="chase_card",
            account_name="Preferred",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2024, 6, 15),
            description="CARD RENEWAL FEE",
            withdrawals_usd=Decimal("95.00"),
            expense_type="General",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="fee3_2",
            tax_year=2025,
            source_bank="chase_card",
            account_name="Preferred",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2025, 6, 15),
            description="CARD RENEWAL FEE",
            withdrawals_usd=Decimal("95.00"),
            expense_type="General",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="fee3_3",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Preferred",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 6, 15),
            description="CARD RENEWAL FEE",
            withdrawals_usd=Decimal("150.00"),
            expense_type="General",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        # Coincidental 2-charge non-bill merchant 18 days off from 1 year -> rejected
        BankTransaction(
            id="shop_1",
            tax_year=2025,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2025, 7, 1),
            description="LOCAL GIFT BOUTIQUE",
            withdrawals_usd=Decimal("50.00"),
            expense_type="Shopping",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="shop_2",
            tax_year=2026,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2026, 7, 19),
            description="LOCAL GIFT BOUTIQUE",
            withdrawals_usd=Decimal("50.00"),
            expense_type="Shopping",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        # Monthly garage pass should STILL be detected despite 'parking' keyword
        *[
            BankTransaction(
                id=f"garage_{m}",
                tax_year=2026,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, m, 1),
                description="DOWNTOWN PARKING GARAGE",
                withdrawals_usd=Decimal("200.00"),
                expense_type="Transport",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            )
            for m in range(4, 8)
        ],
    ]

    report = detect_recurring_series(txs, as_of_date=date(2026, 8, 1))
    merchants = {s.merchant: s for s in report.series}

    assert "60774 - Sfo Parking It-A" not in merchants
    assert "Local Gift Boutique" not in merchants
    assert "Annual Membership Fee" in merchants
    assert "Card Renewal Fee" in merchants
    assert "Downtown Parking Garage" in merchants

    annual_fee = merchants["Annual Membership Fee"]
    assert annual_fee.cadence == "annual"
    assert annual_fee.latest_amount_usd == Decimal("795.00")
    assert annual_fee.has_price_creep is True
    assert annual_fee.price_delta_usd == Decimal("245.00")

    renewal_fee = merchants["Card Renewal Fee"]
    assert renewal_fee.cadence == "annual"
    assert renewal_fee.latest_amount_usd == Decimal("150.00")
    assert renewal_fee.has_price_creep is True

    # Dismissing a merchant excludes it from the report
    filtered = detect_recurring_series(
        txs,
        as_of_date=date(2026, 8, 1),
        dismissed_merchants={"annual membership fee"},
    )
    assert all(s.merchant != "Annual Membership Fee" for s in filtered.series)


def test_setup_accounts_sync_freshness_touch_close_reopen(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import sqlite3
    from datetime import UTC, datetime, timedelta

    from centsibility.config import TaxBucket
    from centsibility.storage.models import UiAccount

    client, db_path, csrf = make_authenticated_client(
        monkeypatch, tmp_path, csrf_path="/setup/accounts"
    )
    store = CentsibilityStore(db_path=db_path)
    store.upsert_account(
        UiAccount(
            id="acct_fresh",
            name="Vanguard Taxable",
            owner_id="primary",
            tax_bucket=TaxBucket.TAXABLE_BROKERAGE,
            balance_usd=Decimal("100000.00"),
            asset_class_weights={"us_equity": Decimal("1.0")},
        )
    )
    store.upsert_account(
        UiAccount(
            id="acct_old",
            name="Old Fidelity 401k",
            owner_id="primary",
            tax_bucket=TaxBucket.TRADITIONAL_401K,
            balance_usd=Decimal("50000.00"),
            asset_class_weights={"us_equity": Decimal("1.0")},
        )
    )
    # Backdate acct_old by 120 days so it triggers both Stale (>=90d) and Lagging (>=30d)
    old_ts = (datetime.now(UTC) - timedelta(days=120)).isoformat()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE accounts SET updated_at = ?, last_synced_at = ? WHERE id = 'acct_old'",
            (old_ts, old_ts),
        )

    # Live price refresh (upsert_lot + touch_sync=False dividend sync) must NOT clear Stale status
    from centsibility.storage.models import UiTaxLot

    store.upsert_lot(
        UiTaxLot(
            id="lot_price_only",
            account_id="acct_old",
            symbol="VTI",
            acquired_date=date(2022, 1, 10),
            quantity=Decimal("10"),
            cost_basis_usd=Decimal("2000.00"),
            current_price_usd=Decimal("280.00"),
            current_value_usd=Decimal("2800.00"),
        )
    )
    old_acct = store.get_account("acct_old")
    assert old_acct is not None
    store.upsert_account(
        old_acct.model_copy(update={"dividend_yield": Decimal("0.015")}),
        touch_sync=False,
    )

    resp = client.get("/setup/accounts")
    assert resp.status_code == 200
    assert "style=" not in resp.text.lower()
    assert "not synced in 3+ months" in resp.text
    assert "Old Fidelity 401k" in resp.text
    assert "Stale" in resp.text
    assert "Up-to-Date" in resp.text

    # 1-click Up-to-Date clears stale/lagging warnings
    touch = client.post(
        "/setup/accounts/acct_old/touch",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert touch.status_code == 200
    assert "not synced in 3+ months" not in touch.text
    assert "Up to date" in touch.text

    # Mark Closed excludes account from active list_accounts() and Total Starting Portfolio
    close = client.post(
        "/setup/accounts/acct_old/close",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert close.status_code == 200
    assert "Closed Accounts" in close.text
    assert "$100,000.00" in close.text
    assert [a.id for a in store.list_accounts()] == ["acct_fresh"]
    assert len(store.list_accounts(include_closed=True)) == 2

    # Reopen restores account to active list and portfolio total ($100k + $2.8k lot)
    reopen = client.post(
        "/setup/accounts/acct_old/reopen",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert reopen.status_code == 200
    assert "Closed Accounts" not in reopen.text
    assert "$102,800.00" in reopen.text
    assert len(store.list_accounts()) == 2
