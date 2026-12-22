"""Tests for negative spend-type filters, YoY year persistence, /import heading,
live rule impact preview, and pre-change backup + intelligent diff on rule re-run.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    AccountKind,
    BankTransaction,
    CategorizationRule,
    EligibilityStatus,
    RuleDirection,
    RuleMatchMode,
)
from tests._helpers import make_authenticated_client


def _seed_sample_txs(store: CentsibilityStore) -> None:
    txs = [
        BankTransaction(
            id="tx-fixed-2024",
            tax_year=2024,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2024, 3, 10),
            description="PG&E ELECTRIC BILL",
            withdrawals_usd=Decimal("180.00"),
            expense_type="Utilities + Insurance",
            eligible_expense=EligibilityStatus.FIXED,
        ),
        BankTransaction(
            id="tx-disc-2025",
            tax_year=2025,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2025, 4, 12),
            description="BLUE BOTTLE COFFEE",
            withdrawals_usd=Decimal("12.50"),
            expense_type="Dining",
            eligible_expense=EligibilityStatus.DISCRETIONARY,
        ),
        BankTransaction(
            id="tx-excl-2025",
            tax_year=2025,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2025, 4, 15),
            description="ONLINE TRANSFER TO SAVINGS",
            withdrawals_usd=Decimal("1500.00"),
            expense_type="Transfer",
            eligible_expense=EligibilityStatus.EXCLUDED,
        ),
        BankTransaction(
            id="tx-unrev-2025",
            tax_year=2025,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2025, 5, 1),
            description="CITY WATER UTILITY",
            withdrawals_usd=Decimal("95.00"),
            expense_type="",
            eligible_expense=EligibilityStatus.UNREVIEWED,
        ),
        BankTransaction(
            id="tx-manual-2025",
            tax_year=2025,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2025, 5, 2),
            description="CITY WATER UTILITY SPECIAL",
            withdrawals_usd=Decimal("210.00"),
            expense_type="Home Maintenance",
            eligible_expense=EligibilityStatus.MAYBE,
            is_manual_override=True,
        ),
    ]
    store.insert_bank_transactions(txs)


def test_negative_spend_type_filters_on_transactions_and_csv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path, _csrf = make_authenticated_client(
        monkeypatch, tmp_path, csrf_path="/expenses/transactions"
    )
    store = CentsibilityStore(db_path=db_path)
    _seed_sample_txs(store)

    # NotExcluded should include Fixed, Discretionary, Maybe, Unreviewed — and exclude Excluded
    resp = client.get("/expenses/transactions?year=2025&eligible=NotExcluded")
    assert resp.status_code == 200
    assert "BLUE BOTTLE COFFEE" in resp.text
    assert "CITY WATER UTILITY" in resp.text
    assert "CITY WATER UTILITY SPECIAL" in resp.text
    assert "ONLINE TRANSFER TO SAVINGS" not in resp.text
    assert "All Except Excluded" in resp.text

    # NotDiscretionary should hide BLUE BOTTLE COFFEE but keep Excluded and Unreviewed
    resp2 = client.get("/expenses/transactions?year=2025&eligible=NotDiscretionary")
    assert resp2.status_code == 200
    assert "BLUE BOTTLE COFFEE" not in resp2.text
    assert "ONLINE TRANSFER TO SAVINGS" in resp2.text
    assert "CITY WATER UTILITY" in resp2.text

    # CSV export also respects NotExcluded
    csv_resp = client.get("/expenses/export/transactions.csv?year=2025&eligible=NotExcluded")
    assert csv_resp.status_code == 200
    assert "BLUE BOTTLE COFFEE" in csv_resp.text
    assert "ONLINE TRANSFER TO SAVINGS" not in csv_resp.text


def test_yoy_remembers_unchecked_years(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path, _csrf = make_authenticated_client(
        monkeypatch, tmp_path, csrf_path="/expenses/import"
    )
    store = CentsibilityStore(db_path=db_path)
    _seed_sample_txs(store)

    # Initial visit shows both 2024 and 2025
    r1 = client.get("/expenses/yoy")
    assert r1.status_code == 200
    assert 'value="2024" checked' in r1.text
    assert 'value="2025" checked' in r1.text

    # User unchecks 2024 and submits the YoY form
    r2 = client.get("/expenses/yoy?yoy_submitted=1&years=2025&scope=upper_bound")
    assert r2.status_code == 200
    assert 'value="2024" checked' not in r2.text
    assert 'value="2025" checked' in r2.text

    # Navigating back to /expenses/yoy with no query params remembers 2024 is unchecked
    r3 = client.get("/expenses/yoy")
    assert r3.status_code == 200
    assert 'value="2024" checked' not in r3.text
    assert 'value="2025" checked' in r3.text

    # Re-checking both years clears the exclusion
    r4 = client.get("/expenses/yoy?yoy_submitted=1&years=2024&years=2025")
    assert r4.status_code == 200
    r5 = client.get("/expenses/yoy")
    assert 'value="2024" checked' in r5.text
    assert 'value="2025" checked' in r5.text


def test_import_heading_and_live_rule_impact_preview(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path, csrf = make_authenticated_client(
        monkeypatch, tmp_path, csrf_path="/expenses/import"
    )
    store = CentsibilityStore(db_path=db_path)
    _seed_sample_txs(store)

    # Heading is consistent with sidebar & other Spending Analyzer pages, and CSP-clean
    page = client.get("/expenses/import")
    assert page.status_code == 200
    assert "<h1>Import &amp; Rules</h1>" in page.text
    assert "style=" not in page.text.lower()

    # CSRF enforced on new POST endpoints
    for path in (
        "/expenses/rules/preview-impact",
        "/expenses/rules/rerun/preview",
        "/expenses/backups/restore",
    ):
        r_no = client.post(path, data={}, follow_redirects=False)
        assert r_no.status_code == 403, f"Expected 403 without CSRF on {path}"

    # Preview impact of a draft rule matching CITY WATER
    prev = client.post(
        "/expenses/rules/preview-impact",
        data={
            "csrf_token": csrf,
            "pattern": "CITY WATER",
            "match_mode": RuleMatchMode.CONTAINS.value,
            "direction": RuleDirection.WITHDRAWAL.value,
            "expense_type": "Utilities + Insurance",
            "eligible_expense": EligibilityStatus.FIXED.value,
        },
        headers={"Accept": "application/json"},
    )
    assert prev.status_code == 200
    payload = prev.json()
    assert payload["ok"] is True
    assert payload["matched_count"] == 2
    assert payload["would_change_count"] == 1
    assert payload["manual_protected_count"] == 1
    statuses = {r["tx_id"]: r["status"] for r in payload["rows"]}
    assert statuses["tx-unrev-2025"] == "would_change"
    assert statuses["tx-manual-2025"] == "manual_protected"

    # Saving the rule and opening ?edit_rule=<id> renders impacted rows server-side immediately
    rule = CategorizationRule(
        id="rule-city-water",
        name="City Water",
        priority=50,
        pattern="CITY WATER",
        direction=RuleDirection.WITHDRAWAL,
        expense_type="Utilities + Insurance",
        eligible_expense=EligibilityStatus.FIXED,
    )
    store.upsert_categorization_rule(rule)
    edit_page = client.get("/expenses/import?edit_rule=rule-city-water")
    assert edit_page.status_code == 200
    assert "CITY WATER UTILITY" in edit_page.text
    assert "Will Update" in edit_page.text
    assert "Manual (Protected)" in edit_page.text


def test_rerun_rules_diff_preview_automatic_backup_and_restore(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path, csrf = make_authenticated_client(
        monkeypatch, tmp_path, csrf_path="/expenses/import"
    )
    store = CentsibilityStore(db_path=db_path)
    _seed_sample_txs(store)

    # Add two rules: one categorizes unreviewed CITY WATER, another recategorizes BLUE BOTTLE
    store.upsert_categorization_rule(
        CategorizationRule(
            id="r-water",
            name="City Water Utility",
            priority=20,
            pattern="CITY WATER",
            direction=RuleDirection.WITHDRAWAL,
            expense_type="Utilities + Insurance",
            eligible_expense=EligibilityStatus.FIXED,
        )
    )
    store.upsert_categorization_rule(
        CategorizationRule(
            id="r-coffee",
            name="Coffee Fixed Override",
            priority=30,
            pattern="BLUE BOTTLE",
            direction=RuleDirection.WITHDRAWAL,
            expense_type="Groceries",
            eligible_expense=EligibilityStatus.FIXED,
        )
    )

    # Step 1: Preview diff on All Non-Manual does NOT mutate the database
    diff_resp = client.post(
        "/expenses/rules/rerun/preview",
        data={"csrf_token": csrf, "include_all_non_manual": "true"},
    )
    assert diff_resp.status_code == 200
    assert "Re-Run Rules Diff Preview" in diff_resp.text
    assert "City Water Utility" in diff_resp.text
    assert "Coffee Fixed Override" in diff_resp.text
    assert "Recategorized" in diff_resp.text
    assert "Net Spend Type Shifts" in diff_resp.text
    assert "Backup &amp; Apply" in diff_resp.text

    # Confirm DB is untouched after preview
    unrev_before = store.get_bank_transaction("tx-unrev-2025")
    disc_before = store.get_bank_transaction("tx-disc-2025")
    assert unrev_before is not None
    assert disc_before is not None
    assert unrev_before.eligible_expense is EligibilityStatus.UNREVIEWED
    assert disc_before.expense_type == "Dining"
    assert store.list_online_backups() == []

    # Step 2: Confirm & Apply creates an automatic backup and updates transactions
    apply_resp = client.post(
        "/expenses/rules/rerun",
        data={"csrf_token": csrf, "include_all_non_manual": "true"},
        follow_redirects=True,
    )
    assert apply_resp.status_code == 200
    assert "Backup saved (" in apply_resp.text

    backups = store.list_online_backups()
    assert len(backups) == 1
    backup_filename = str(backups[0]["filename"])
    assert "pre-rerun-all" in backup_filename

    # Transactions were updated, manual override stayed protected
    unrev_after = store.get_bank_transaction("tx-unrev-2025")
    disc_after = store.get_bank_transaction("tx-disc-2025")
    manual_after = store.get_bank_transaction("tx-manual-2025")
    assert unrev_after is not None
    assert disc_after is not None
    assert manual_after is not None
    assert unrev_after.eligible_expense is EligibilityStatus.FIXED
    assert disc_after.expense_type == "Groceries"
    assert manual_after.expense_type == "Home Maintenance"

    # Step 3: Restore from the automatic backup reverts the changes cleanly
    restore_resp = client.post(
        "/expenses/backups/restore",
        data={"csrf_token": csrf, "backup_filename": backup_filename},
        follow_redirects=True,
    )
    assert restore_resp.status_code == 200
    assert "Restored database from backup" in restore_resp.text
    unrev_restored = store.get_bank_transaction("tx-unrev-2025")
    disc_restored = store.get_bank_transaction("tx-disc-2025")
    assert unrev_restored is not None
    assert disc_restored is not None
    assert unrev_restored.eligible_expense is EligibilityStatus.UNREVIEWED
    assert disc_restored.expense_type == "Dining"
