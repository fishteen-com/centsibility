"""Phase 8A tests: rules engine, import preview, UI security, and Planning isolation."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from centsibility.domain.expense_analyzer import (
    apply_rules_to_transaction,
    build_import_preview,
    build_starter_rules,
)
from centsibility.ingestion.bank_csv import parse_bank_csv
from centsibility.main import create_app
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    AccountKind,
    BankTransaction,
    CategorizationRule,
    DepositEligibility,
    EligibilityStatus,
    RuleDirection,
    RuleMatchMode,
)
from tests._helpers import cached_passphrase_hash, make_authenticated_client


def _make_auth_client(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[TestClient, Path, str]:
    return make_authenticated_client(
        monkeypatch,
        tmp_path,
        passphrase="spending-analyzer-test-pass-2026",
        session_secret="c" * 64,
        csrf_path="/expenses/import",
    )


def test_rules_priority_manual_override_and_issuer_category_fallback() -> None:
    r_low = CategorizationRule(
        id="r1",
        name="Specific PG&E",
        priority=10,
        pattern="PG&E",
        expense_type="Utilities + Insurance",
        eligible_expense=EligibilityStatus.FIXED,
    )
    r_high = CategorizationRule(
        id="r2",
        name="Catchall Utility",
        priority=50,
        pattern="PG&E",
        expense_type="General",
        eligible_expense=EligibilityStatus.MAYBE,
    )
    r_regex = CategorizationRule(
        id="r3",
        name="Regex Travel Issuer",
        priority=20,
        account_kind=AccountKind.CREDIT_CARD,
        match_mode=RuleMatchMode.REGEX,
        match_issuer_category=True,
        pattern=r"^travel$",
        expense_type="Travel",
        eligible_expense=EligibilityStatus.DISCRETIONARY,
    )

    tx = BankTransaction(
        id="tx1",
        tax_year=2025,
        source_bank="sfcu",
        account_name="Checking",
        account_kind=AccountKind.BANK,
        tx_date=date(2025, 2, 1),
        description="PG&E WEB ONLINE PAYMENT",
        withdrawals_usd=Decimal("240.00"),
    )
    tagged, matched = apply_rules_to_transaction(tx, [r_high, r_low])
    assert matched is not None and matched.id == "r1"
    assert tagged.expense_type == "Utilities + Insurance"
    assert tagged.eligible_expense is EligibilityStatus.FIXED

    # Manual override is never overwritten by rules
    manual_tx = tx.model_copy(
        update={
            "expense_type": "Home Maintenance",
            "eligible_expense": EligibilityStatus.MAYBE,
            "is_manual_override": True,
        }
    )
    unchanged, matched2 = apply_rules_to_transaction(manual_tx, [r_low])
    assert matched2 is None
    assert unchanged.expense_type == "Home Maintenance"

    # Credit card issuer_category regex rule
    card_travel = BankTransaction(
        id="tx2",
        tax_year=2025,
        source_bank="chase_card",
        account_name="Sapphire",
        account_kind=AccountKind.CREDIT_CARD,
        tx_date=date(2025, 3, 1),
        description="ALASKA AIRLINES",
        issuer_category="Travel",
        withdrawals_usd=Decimal("412.00"),
    )
    t_card, m_card = apply_rules_to_transaction(card_travel, [r_regex])
    assert m_card is not None and m_card.id == "r3"
    assert t_card.expense_type == "Travel"
    assert t_card.eligible_expense is EligibilityStatus.DISCRETIONARY

    # Credit card Groceries auto-defaults to Fixed; Uber Eats -> Dining; Uber/Lyft -> Transport
    card_groceries = BankTransaction(
        id="tx3",
        tax_year=2025,
        source_bank="capital_one",
        account_name="Venture X",
        account_kind=AccountKind.CREDIT_CARD,
        tx_date=date(2025, 3, 5),
        description="TRADER JOES",
        issuer_category="Groceries",
        withdrawals_usd=Decimal("95.00"),
    )
    t_groc, m_groc = apply_rules_to_transaction(card_groceries, [])
    assert m_groc is None
    assert t_groc.expense_type == "Groceries"
    assert t_groc.eligible_expense is EligibilityStatus.FIXED

    card_uber_eats = BankTransaction(
        id="tx4",
        tax_year=2025,
        source_bank="chase_card",
        account_name="Sapphire",
        account_kind=AccountKind.CREDIT_CARD,
        tx_date=date(2025, 3, 6),
        description="UBER EATS HELP.UBER.COM",
        issuer_category="Food & Drink",
        withdrawals_usd=Decimal("32.00"),
    )
    t_ue, _ = apply_rules_to_transaction(card_uber_eats, build_starter_rules())
    assert t_ue.expense_type == "Dining"
    assert t_ue.eligible_expense is EligibilityStatus.DISCRETIONARY

    card_lyft = BankTransaction(
        id="tx5",
        tax_year=2025,
        source_bank="chase_card",
        account_name="Sapphire",
        account_kind=AccountKind.CREDIT_CARD,
        tx_date=date(2025, 3, 7),
        description="LYFT *RIDE SAT 5PM",
        issuer_category="Travel",
        withdrawals_usd=Decimal("24.50"),
    )
    t_lyft, _ = apply_rules_to_transaction(card_lyft, build_starter_rules())
    assert t_lyft.expense_type == "Transport"
    assert t_lyft.eligible_expense is EligibilityStatus.DISCRETIONARY


def test_double_count_guard_warns_when_bank_cc_autopay_overlaps_card_csv() -> None:
    card_csv = (
        "Trans. Date,Post Date,Description,Amount,Category\n"
        "05/01/2025,05/02/2025,TRADER JOES,110.00,Supermarkets\n"
    )
    parsed = parse_bank_csv(card_csv)
    preview = build_import_preview(
        detected_format=parsed.detected_format.value,
        parsed_transactions=parsed.transactions,
        existing_fingerprints=set(),
        rules=build_starter_rules(),
        existing_credit_card_years=set(),
        existing_bank_cc_autopay_years={2025},
    )
    assert any("Double-Count Guard" in w and "2025" in w for w in preview.warnings)


def test_expenses_import_ui_end_to_end_security_and_planning_isolation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Unauthenticated redirect check
    secrets_dir = tmp_path / "sec_unauth"
    secrets_dir.mkdir()
    (secrets_dir / "ui_passphrase_hash").write_text(
        cached_passphrase_hash("pass123456") + "\n", encoding="utf-8"
    )
    (secrets_dir / "session_secret").write_text("d" * 64 + "\n", encoding="utf-8")
    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(tmp_path / "u.db"))
    monkeypatch.setenv("SECRETS_DIR", str(secrets_dir))
    monkeypatch.setenv("SECURE_COOKIES", "false")
    unauth_client = TestClient(create_app())
    unauth_resp = unauth_client.get("/expenses/import", follow_redirects=False)
    assert unauth_resp.status_code == 303
    assert unauth_resp.headers["location"] == "/login"

    # Authenticated session
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    # Strict CSP & zero inline styles on /expenses/import
    page = client.get("/expenses/import")
    assert page.status_code == 200
    assert "default-src 'self'" in page.headers["content-security-policy"]
    assert "style=" not in page.text.lower()
    assert "Standalone Mode" in page.text

    # CSRF enforced on all new POST routes
    for path in (
        "/expenses/import/preview",
        "/expenses/import/commit",
        "/expenses/rules/save",
        "/expenses/rules/seed-starter",
        "/expenses/rules/rerun",
        "/expenses/rules/nonexistent/toggle",
        "/expenses/rules/nonexistent/delete",
    ):
        resp_no_csrf = client.post(path, data={}, follow_redirects=False)
        assert resp_no_csrf.status_code == 403, f"Expected 403 without CSRF on {path}"

    # Capture planning setup state & fingerprint BEFORE any Spending Analyzer mutations
    fp_before = store.state_fingerprint()
    progress_before = store.get_setup_progress()
    assert progress_before.spending_done is False

    # Seed starter rules (idempotent)
    r_seed = client.post(
        "/expenses/rules/seed-starter",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert r_seed.status_code == 200
    assert len(store.list_categorization_rules()) >= 10
    first_count = len(store.list_categorization_rules())
    client.post("/expenses/rules/seed-starter", data={"csrf_token": csrf})
    assert len(store.list_categorization_rules()) == first_count

    # Upload SFCU CSV -> Preview -> Commit
    sfcu_csv = (
        "Date,Account,Description,Deposits,Withdrawals\n"
        "01/10/2025,Checking,DISCOVER E-PAYMENT,,$900.00\n"
        "01/12/2025,Checking,PG&E ONLINE,,$185.50\n"
        "01/14/2025,Checking,CITY WATER UTILITY,,$95.00\n"
        '01/15/2025,Checking,IRS TREAS 310,,"$2,500.00"\n'
    )
    prev_resp = client.post(
        "/expenses/import/preview",
        data={"csrf_token": csrf, "csv_format": "auto"},
        files={"csv_file": ("sfcu.csv", sfcu_csv.encode("utf-8"), "text/csv")},
    )
    assert prev_resp.status_code == 200
    assert "+4 New" in prev_resp.text
    assert "SFCU Checking/Savings" in prev_resp.text

    payload_match = re.search(r'name="payload_json"\s+value="([^"]+)"', prev_resp.text)
    assert payload_match is not None
    import html as html_lib

    payload_json = html_lib.unescape(payload_match.group(1))
    commit_resp = client.post(
        "/expenses/import/commit",
        data={"csrf_token": csrf, "payload_json": payload_json},
        follow_redirects=True,
    )
    assert commit_resp.status_code == 200
    assert "Imported 4 new transaction(s)." in commit_resp.text

    txs = store.list_bank_transactions()
    assert len(txs) == 4
    by_desc = {t.description: t for t in txs}
    assert by_desc["DISCOVER E-PAYMENT"].expense_type == "Credit Card"
    # Checking CC autopay stays Unreviewed until matched to an imported Discover card CSV
    assert by_desc["DISCOVER E-PAYMENT"].eligible_expense is EligibilityStatus.UNREVIEWED
    assert by_desc["IRS TREAS 310"].expense_type == "Income Tax"
    assert by_desc["IRS TREAS 310"].eligible_expense is EligibilityStatus.EXCLUDED
    assert by_desc["PG&E ONLINE"].expense_type == "Utilities + Insurance"
    assert by_desc["PG&E ONLINE"].eligible_expense is EligibilityStatus.FIXED
    assert by_desc["CITY WATER UTILITY"].eligible_expense is EligibilityStatus.UNREVIEWED

    # Re-uploading identical CSV skips all 4 duplicates
    dup_resp = client.post(
        "/expenses/import/preview",
        data={"csrf_token": csrf, "csv_format": "auto"},
        files={"csv_file": ("sfcu.csv", sfcu_csv.encode("utf-8"), "text/csv")},
    )
    assert dup_resp.status_code == 200
    assert "+0 New" in dup_resp.text
    assert "4 Duplicates Skipped" in dup_resp.text

    # Add custom rule for CITY WATER and re-run on unreviewed rows
    r_save = client.post(
        "/expenses/rules/save",
        data={
            "csrf_token": csrf,
            "name": "City Water",
            "priority": "40",
            "direction": RuleDirection.WITHDRAWAL.value,
            "match_mode": RuleMatchMode.CONTAINS.value,
            "pattern": "CITY WATER",
            "expense_type": "Utilities + Insurance",
            "eligible_expense": EligibilityStatus.FIXED.value,
            "enabled": "true",
        },
        follow_redirects=True,
    )
    assert r_save.status_code == 200
    assert "City Water" in r_save.text

    r_rerun = client.post(
        "/expenses/rules/rerun",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert r_rerun.status_code == 200
    assert "updated 1 transaction(s)" in r_rerun.text
    water_after = {t.description: t for t in store.list_bank_transactions()}["CITY WATER UTILITY"]
    assert water_after.expense_type == "Utilities + Insurance"
    assert water_after.eligible_expense is EligibilityStatus.FIXED

    # Upload Discover Credit Card CSV -> triggers Double-Count Guard notice (2025 overlap)
    discover_csv = (
        "Trans. Date,Post Date,Description,Amount,Category\n"
        "01/20/2025,01/21/2025,WHOLE FOODS,140.25,Supermarkets\n"
        "01/25/2025,01/25/2025,DIRECTPAY FULL BALANCE,-900.00,Payments and Credits\n"
    )
    disc_prev = client.post(
        "/expenses/import/preview",
        data={"csrf_token": csrf, "csv_format": "auto"},
        files={"csv_file": ("discover.csv", discover_csv.encode("utf-8"), "text/csv")},
    )
    assert disc_prev.status_code == 200
    assert "Discover Credit Card" in disc_prev.text
    assert "Double-Count Guard" in disc_prev.text

    # Toggle and delete custom rule
    water_rule = next(r for r in store.list_categorization_rules() if r.name == "City Water")
    t_resp = client.post(
        f"/expenses/rules/{water_rule.id}/toggle",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert t_resp.status_code == 200
    toggled = store.get_categorization_rule(water_rule.id)
    assert toggled is not None and toggled.enabled is False

    d_resp = client.post(
        f"/expenses/rules/{water_rule.id}/delete",
        data={"csrf_token": csrf},
        follow_redirects=True,
    )
    assert d_resp.status_code == 200
    assert store.get_categorization_rule(water_rule.id) is None

    # Planning isolation check: /setup/spending and setup_progress remain 100% untouched!
    assert store.get_setup_progress().spending_done is False
    assert store.get_spending() is None
    # Note: db file size changed, so compare the table-level fingerprint prefix before `:sz:`
    assert store.state_fingerprint().split("|sz:")[0] == fp_before.split("|sz:")[0]


def test_expenses_transactions_grid_inline_bulk_split_rule_and_double_count_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    # Seed sample bank + card rows
    bank_csv = (
        "Date,Account,Description,Deposits,Withdrawals\n"
        "02/01/2025,Checking,CHASE CREDIT CRD AUTOPAY,,$1200.00\n"
        "02/05/2025,Checking,COSTCO WHSE #101,,$200.00\n"
        "02/10/2025,Checking,LOCAL FIBER ISP,,$85.00\n"
        "02/12/2025,Checking,LOCAL FIBER ISP,,$85.00\n"
    )
    card_csv = (
        "Transaction Date,Post Date,Description,Category,Type,Amount,Memo\n"
        "02/03/2025,02/04/2025,TRADER JOES,Groceries,Sale,-135.50,\n"
        "02/08/2025,02/09/2025,DELTA AIRLINES,Travel,Return,50.00,Bag refund\n"
    )
    rules = build_starter_rules()
    store.seed_starter_categorization_rules(rules)
    active_rules = store.list_categorization_rules(enabled_only=True)
    for raw in (bank_csv, card_csv):
        parsed = parse_bank_csv(raw)
        tagged = [apply_rules_to_transaction(t, active_rules)[0] for t in parsed.transactions]
        store.insert_bank_transactions(tagged)

    # GET /expenses/transactions: strict CSP, zero inline style/onclick, Double-Count banner visible
    grid = client.get("/expenses/transactions?year=2025")
    assert grid.status_code == 200
    assert "default-src 'self'" in grid.headers["content-security-policy"]
    assert "style=" not in grid.text.lower()
    assert "onclick=" not in grid.text.lower()
    assert "Double-Count Guard (2025 — Chase)" in grid.text
    assert "Quick Review — Top Merchants" in grid.text
    assert "LOCAL FIBER ISP" in grid.text

    # CSRF enforced on all Phase 8B POST endpoints
    all_txs = store.list_bank_transactions()
    sample_id = all_txs[0].id
    for path in (
        f"/expenses/transactions/{sample_id}/update",
        "/expenses/transactions/bulk",
        "/expenses/transactions/manual",
        f"/expenses/transactions/{sample_id}/split",
        f"/expenses/transactions/{sample_id}/unsplit",
        "/expenses/transactions/double-count/exclude",
        "/expenses/transactions/match-cc",
        "/expenses/transactions/cc/track-checking",
        "/expenses/transactions/cc/exclude-issuer",
        "/expenses/transactions/cc/apply-decisions",
        "/expenses/transactions/quick-triage/apply-all",
        f"/expenses/transactions/{sample_id}/double-count/dismiss",
        "/expenses/transactions/save-rule",
        "/expenses/transactions/apply-similar",
    ):
        assert client.post(path, data={}, follow_redirects=False).status_code == 403

    # Inline single-row update + open-redirect protection on return_qs
    tj = next(t for t in all_txs if t.description == "TRADER JOES")
    upd_resp = client.post(
        f"/expenses/transactions/{tj.id}/update",
        data={
            "csrf_token": csrf,
            "return_qs": "https://evil.example/phish?year=2025&eligible=Unreviewed",
            "expense_type": "Groceries",
            "eligible_expense": "Fixed",
            "deposit_type": "",
            "eligible_deposit": "",
            "comments": "Weekly groceries",
        },
        follow_redirects=False,
    )
    assert upd_resp.status_code == 303
    assert upd_resp.headers["location"].startswith("/expenses/transactions")
    assert "evil.example" not in upd_resp.headers["location"]
    tj_saved = store.get_bank_transaction(tj.id)
    assert tj_saved is not None
    assert tj_saved.eligible_expense is EligibilityStatus.FIXED
    assert tj_saved.comments == "Weekly groceries"
    assert tj_saved.is_manual_override is True

    # "Save as Auto-Rule" from transaction with apply_now=true tags BOTH Local Fiber ISP rows
    rule_resp = client.post(
        "/expenses/transactions/save-rule",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2025",
            "name": "Local Fiber Internet",
            "pattern": "LOCAL FIBER ISP",
            "priority": "60",
            "source_bank": "sfcu",
            "account_kind": "bank",
            "direction": "withdrawal",
            "expense_type": "Utilities + Insurance",
            "eligible_expense": "Fixed",
            "apply_now": "true",
        },
        follow_redirects=True,
    )
    assert rule_resp.status_code == 200
    assert "Applied immediately to 2 unreviewed transaction(s)." in rule_resp.text

    # 1-to-N Split Transaction: mismatch rejected, exact sum succeeds, then Unsplit restores
    costco = next(t for t in all_txs if "COSTCO" in t.description)
    bad_split = client.post(
        f"/expenses/transactions/{costco.id}/split",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2025",
            "part_amount_usd": ["100.00", "90.00"],
            "part_expense_type": ["Groceries", "Shopping"],
            "part_eligible_expense": ["Fixed", "Discretionary"],
            "part_comments": ["Food", "Supplies"],
        },
        follow_redirects=True,
    )
    assert bad_split.status_code == 200
    assert "must equal parent amount" in bad_split.text

    good_split = client.post(
        f"/expenses/transactions/{costco.id}/split",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2025",
            "part_amount_usd": ["125.00", "75.00"],
            "part_expense_type": ["Groceries", "Home Maintenance"],
            "part_eligible_expense": ["Fixed", "Fixed"],
            "part_comments": ["Food", "Garage"],
        },
        follow_redirects=True,
    )
    assert good_split.status_code == 200
    assert "Split transaction into 2 exact-sum rows." in good_split.text

    unsplit = client.post(
        f"/expenses/transactions/{costco.id}/unsplit",
        data={"csrf_token": csrf, "return_qs": "year=2025"},
        follow_redirects=True,
    )
    assert unsplit.status_code == 200
    assert "Unsplit transaction" in unsplit.text

    # Bulk tag + Manual entry + 1-click Double-Count Guard exclude
    manual_resp = client.post(
        "/expenses/transactions/manual",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2025",
            "tx_date": "2025-02-20",
            "source_bank": "manual",
            "account_name": "Cash",
            "account_kind": "bank",
            "description": "Farmers Market Cash",
            "withdrawals_usd": "42.00",
            "expense_type": "Groceries",
            "eligible_expense": "Fixed",
        },
        follow_redirects=True,
    )
    assert manual_resp.status_code == 200
    assert "Farmers Market Cash" in manual_resp.text

    manual_tx = next(
        t for t in store.list_bank_transactions() if t.description == "Farmers Market Cash"
    )
    bulk_resp = client.post(
        "/expenses/transactions/bulk",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2025",
            "bulk_action": "tag",
            "tx_ids": [manual_tx.id],
            "bulk_expense_type": "Dining",
            "bulk_eligible_expense": "Maybe",
        },
        follow_redirects=True,
    )
    assert bulk_resp.status_code == 200
    manual_after = store.get_bank_transaction(manual_tx.id)
    assert manual_after is not None
    assert manual_after.expense_type == "Dining"
    assert manual_after.eligible_expense is EligibilityStatus.MAYBE

    dc_resp = client.post(
        "/expenses/transactions/double-count/exclude",
        data={"csrf_token": csrf, "tax_year": "2025", "return_qs": "year=2025"},
        follow_redirects=True,
    )
    assert dc_resp.status_code == 200
    assert "excluded 1 checking CC autopay row(s) for 2025" in dc_resp.text
    assert "Double-Count Guard (2025" not in dc_resp.text

    # Planning isolation still strictly preserved
    assert store.get_setup_progress().spending_done is False
    assert store.get_spending() is None


def test_expenses_summary_yoy_reconciliation_and_exports_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import io

    from openpyxl import load_workbook

    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    # Seed multi-year transactions (2024 and 2025)
    store.insert_bank_transactions(
        [
            BankTransaction(
                id="s24_1",
                tax_year=2024,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2024, 3, 1),
                description="PG&E",
                withdrawals_usd=Decimal("1200.00"),
                expense_type="Utilities + Insurance",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="s25_1",
                tax_year=2025,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 3, 1),
                description="PG&E",
                withdrawals_usd=Decimal("1500.00"),
                expense_type="Utilities + Insurance",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="s25_2",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 6, 15),
                description="=COSTCO",
                withdrawals_usd=Decimal("2100.00"),
                expense_type="Groceries",
                eligible_expense=EligibilityStatus.FIXED,
            ),
        ]
    )

    # Strict CSP and zero inline styles/onclick on summary & YoY pages
    for url in ("/expenses/summary?year=2025", "/expenses/yoy"):
        resp = client.get(url)
        assert resp.status_code == 200
        assert "default-src 'self'" in resp.headers["content-security-policy"]
        assert "style=" not in resp.text.lower()
        assert "onclick=" not in resp.text.lower()

    # CSRF enforced on reconciliation POST endpoints
    for path in (
        "/expenses/summary/reconciliation/save",
        "/expenses/summary/reconciliation/missing/delete",
        "/expenses/summary/reconciliation/copy",
    ):
        assert client.post(path, data={}, follow_redirects=False).status_code == 403

    # Add linked reconciliation bucket (Utilities + Insurance = $1,500) -> Residual Diff = $2,100
    r_add = client.post(
        "/expenses/summary/reconciliation/save",
        data={
            "csrf_token": csrf,
            "tax_year": "2025",
            "include_maybe": "false",
            "label": "Utilities + Insurance",
            "bucket_kind": "category",
            "source_mode": "linked_expense_type",
            "linked_expense_type": "Utilities + Insurance",
            "notes": "Auto-linked",
        },
        follow_redirects=True,
    )
    assert r_add.status_code == 200
    assert "$3,600.00" in r_add.text
    assert "$2,100.00" in r_add.text

    # Copy reconciliation buckets from 2025 to 2024
    r_copy = client.post(
        "/expenses/summary/reconciliation/copy",
        data={
            "csrf_token": csrf,
            "source_year": "2025",
            "target_year": "2024",
            "include_maybe": "false",
        },
        follow_redirects=True,
    )
    assert r_copy.status_code == 200
    assert "Copied 1 reconciliation bucket(s) from 2025 to 2024." in r_copy.text
    assert len(store.list_reconciliation_items(2024)) == 1

    # Delete bucket from 2024
    item_2024 = store.list_reconciliation_items(2024)[0]
    r_del = client.post(
        f"/expenses/summary/reconciliation/{item_2024.id}/delete",
        data={"csrf_token": csrf, "tax_year": "2024"},
        follow_redirects=True,
    )
    assert r_del.status_code == 200
    assert store.list_reconciliation_items(2024) == []

    # YoY view shows both 2024 and 2025 side-by-side
    yoy_page = client.get("/expenses/yoy?annualize_partial=0")
    assert yoy_page.status_code == 200
    assert "$1,200.00" in yoy_page.text
    assert "$3,600.00" in yoy_page.text

    # Exports return valid CSV and OpenPyXL .xlsx with formula neutralization
    sum_csv = client.get("/expenses/export/summary.csv?year=2025")
    assert sum_csv.status_code == 200
    assert "3600.00" in sum_csv.text

    yoy_csv = client.get("/expenses/export/yoy.csv")
    assert yoy_csv.status_code == 200
    assert "2024_Annual_USD" in yoy_csv.text

    tx_csv = client.get("/expenses/export/transactions.csv?year=2025")
    assert tx_csv.status_code == 200
    assert "'=COSTCO" in tx_csv.text

    xlsx_resp = client.get("/expenses/export/summary.xlsx?year=2025")
    assert xlsx_resp.status_code == 200
    wb = load_workbook(io.BytesIO(xlsx_resp.content))
    assert wb.sheetnames == ["2025 Aggregate", "YoY Aggregate", "2025 Transactions"]

    # Planning isolation remains 100% intact
    assert store.get_setup_progress().spending_done is False
    assert store.get_spending() is None


def test_single_tx_edit_suggests_auto_rule_and_applies_to_matching_card_rows(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    # 3 Costco purchases auto-defaulted as Shopping / Discretionary on credit card
    store.insert_bank_transactions(
        [
            BankTransaction(
                id="c1",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 1, 5),
                description="COSTCO WHSE #0421",
                withdrawals_usd=Decimal("180.00"),
                expense_type="Shopping",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="c2",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 2, 5),
                description="COSTCO WHSE #0421",
                withdrawals_usd=Decimal("210.00"),
                expense_type="Shopping",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="c3",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 3, 5),
                description="COSTCO WHSE #0421",
                withdrawals_usd=Decimal("160.00"),
                expense_type="Shopping",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
        ]
    )

    # Edit ONE row to Groceries / Fixed -> banner suggests rule for the 2 other matching rows!
    resp = client.post(
        "/expenses/transactions/c1/update",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2025",
            "expense_type": "Groceries",
            "eligible_expense": "Fixed",
            "deposit_type": "",
            "eligible_deposit": "",
            "comments": "",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "Create Auto-Rule?" in resp.text
    assert "2 other matching rows" in resp.text
    assert "COSTCO WHSE" in resp.text
    assert "style=" not in resp.text.lower()

    # Accept the suggested rule -> saves rule AND updates c2 and c3 even though not Unreviewed!
    apply_resp = client.post(
        "/expenses/transactions/save-rule",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2025",
            "name": "COSTCO WHSE",
            "pattern": "COSTCO WHSE",
            "priority": "60",
            "source_bank": "chase_card",
            "account_kind": "credit_card",
            "direction": "withdrawal",
            "expense_type": "Groceries",
            "eligible_expense": "Fixed",
            "apply_to_all_matching": "true",
        },
        follow_redirects=True,
    )
    assert apply_resp.status_code == 200
    assert "Applied to 2 matching transaction(s)." in apply_resp.text

    for tx_id in ("c1", "c2", "c3"):
        row = store.get_bank_transaction(tx_id)
        assert row is not None
        assert row.expense_type == "Groceries"
        assert row.eligible_expense is EligibilityStatus.FIXED


def test_transaction_row_category_renders_native_select_dropdown_and_custom_option(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Regression: row Expense Type must render a native <select> dropdown, not datalist."""
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    store.insert_bank_transactions(
        [
            BankTransaction(
                id="row_dd_1",
                tax_year=2026,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, 5, 10),
                description="LOCAL HARDWARE",
                withdrawals_usd=Decimal("95.00"),
                expense_type="Shopping",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
        ]
    )

    page = client.get("/expenses/transactions?year=2026")
    assert page.status_code == 200
    # Must use native <select> bound to the row's form (with Custom option), NOT text input
    assert (
        '<select class="tx-select tx-cat-select" name="expense_type" form="txf-row_dd_1"'
        in page.text
    )
    assert '<option value="Shopping" selected>Shopping</option>' in page.text
    assert '<option value="Groceries" >Groceries</option>' in page.text
    assert '<option value="__custom__">+ Custom category…</option>' in page.text
    assert 'name="expense_type" list="expense-type-list" value="Shopping"' not in page.text
    assert "style=" not in page.text.lower()
    assert "onclick=" not in page.text.lower()

    # Selecting "+ Custom category…" resolves expense_type_custom and adds it to future dropdowns
    resp = client.post(
        "/expenses/transactions/row_dd_1/update",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "expense_type": "__custom__",
            "expense_type_custom": "Savings / Investment",
            "eligible_expense": "Excluded",
            "deposit_type": "",
            "eligible_deposit": "",
            "comments": "Down payment transfer",
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    saved = store.get_bank_transaction("row_dd_1")
    assert saved is not None
    assert saved.expense_type == "Savings / Investment"
    assert saved.eligible_expense is EligibilityStatus.EXCLUDED
    assert (
        '<option value="Savings / Investment" selected>Savings / Investment</option>'
        in resp.text
    )

    # Bulk custom category also resolves cleanly
    bulk_resp = client.post(
        "/expenses/transactions/bulk",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "bulk_action": "tag",
            "tx_ids": ["row_dd_1"],
            "bulk_expense_type": "__custom__",
            "bulk_expense_type_custom": "Capital / One-Time",
            "bulk_eligible_expense": "Excluded",
        },
        follow_redirects=True,
    )
    assert bulk_resp.status_code == 200
    saved2 = store.get_bank_transaction("row_dd_1")
    assert saved2 is not None
    assert saved2.expense_type == "Capital / One-Time"


def test_quick_triage_batch_apply_all_and_stays_open_after_refresh(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    store.insert_bank_transactions(
        [
            BankTransaction(
                id="qt1",
                tax_year=2026,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 1, 5),
                description="ACH Debit ACME CREDIT UNION 44750001 - PPD",
                withdrawals_usd=Decimal("3200.00"),
            ),
            BankTransaction(
                id="qt2",
                tax_year=2026,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 2, 5),
                description="ACH Debit ACME CREDIT UNION 44750001 - PPD",
                withdrawals_usd=Decimal("3200.00"),
            ),
            BankTransaction(
                id="qt3",
                tax_year=2026,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 2, 10),
                description="ACH Debit REMITLY INC 98765432 B - REMITTANCE",
                withdrawals_usd=Decimal("500.00"),
            ),
            BankTransaction(
                id="qt4",
                tax_year=2026,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 2, 12),
                description="LOCAL GARDEN NURSERY",
                withdrawals_usd=Decimal("80.00"),
            ),
        ]
    )

    # Batch-apply 2 of 3 Quick-Triage rows (leaving 3rd skipped!) -> redirect preserves triage=1
    resp = client.post(
        "/expenses/transactions/quick-triage/apply-all",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "qt_source_bank": ["sfcu", "sfcu", "sfcu"],
            "qt_account_kind": ["bank", "bank", "bank"],
            "qt_pattern": [
                "ACH Debit ACME CREDIT UNION",
                "ACH Debit REMITLY INC",
                "LOCAL GARDEN NURSERY",
            ],
            "qt_expense_type": ["Housing", "__custom__", ""],
            "qt_expense_type_custom": ["", "Family Support", ""],
            "qt_eligible_expense": ["Fixed", "Discretionary", ""],
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "triage=1" in resp.headers["location"]
    assert resp.headers["location"].endswith("#quick-triage")

    # Follow redirect: Quick-Triage panel MUST remain open with the remaining unreviewed merchant
    page = client.get(resp.headers["location"])
    assert page.status_code == 200
    assert "Saved 2 auto-rule(s) and categorized 3 matching transaction(s)." in page.text
    assert '<details id="quick-triage" class="section-card" open>' in page.text
    assert "LOCAL GARDEN NURSERY" in page.text

    qt1 = store.get_bank_transaction("qt1")
    qt2 = store.get_bank_transaction("qt2")
    qt3 = store.get_bank_transaction("qt3")
    qt4 = store.get_bank_transaction("qt4")
    assert qt1 is not None and qt1.expense_type == "Housing"
    assert qt2 is not None and qt2.eligible_expense is EligibilityStatus.FIXED
    assert qt3 is not None and qt3.expense_type == "Family Support"
    assert qt3.eligible_expense is EligibilityStatus.DISCRETIONARY
    assert qt4 is not None and qt4.eligible_expense is EligibilityStatus.UNREVIEWED


def test_cc_payment_row_level_matcher_and_batch_decisions_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Each checking CC payment shows matched card charges inline and supports per-row decisions."""
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    store.insert_bank_transactions(
        [
            # Two Chase checking payments: Card #1 matches Sapphire CSV; Card #2 has no CSV
            BankTransaction(
                id="b_ch1",
                tax_year=2026,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 2, 19),
                description="ACH Debit CHASE CREDIT CRD EPAY",
                withdrawals_usd=Decimal("570.00"),
                expense_type="Credit Card",
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
            BankTransaction(
                id="b_ch2",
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
            # Imported Chase Sapphire charges summing to $570.00 + matching payment row
            BankTransaction(
                id="c_sap_a",
                tax_year=2026,
                source_bank="chase_card",
                account_name="Chase Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, 1, 10),
                description="WHOLE FOODS MARKET",
                withdrawals_usd=Decimal("220.00"),
                expense_type="Groceries",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="c_sap_b",
                tax_year=2026,
                source_bank="chase_card",
                account_name="Chase Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, 1, 18),
                description="DELTA AIRLINES",
                withdrawals_usd=Decimal("350.00"),
                expense_type="Travel",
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
                deposits_usd=Decimal("570.00"),
                deposit_type="CC Payment",
                expense_type="CC Payment",
                eligible_expense=EligibilityStatus.EXCLUDED,
            ),
        ]
    )

    page = client.get("/expenses/transactions?year=2026")
    assert page.status_code == 200
    assert "style=" not in page.text.lower()
    assert "onclick=" not in page.text.lower()
    # Bank row #1 shows matched card payment + itemized card charges right under the bank row
    assert "Matched to Chase Sapphire" in page.text
    assert "WHOLE FOODS MARKET" in page.text
    assert "DELTA AIRLINES" in page.text
    assert "exact statement match" in page.text
    # Bank row #2 stands out clearly as likely 2nd Chase card
    assert "Likely 2nd Chase Card" in page.text

    # Apply different decisions per row in ONE batch: exclude Card #1, count Card #2 as spending
    resp = client.post(
        "/expenses/transactions/cc/apply-decisions",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "cc_tx_id": ["b_ch1", "b_ch2"],
            "cc_action": ["exclude", "count_discretionary"],
            "cc_label": ["Credit Card (Chase #2)", "Credit Card (Chase #2)"],
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "excluded 1 payment(s) as transfers and counted 1 payment(s) as spending" in resp.text

    ch1 = store.get_bank_transaction("b_ch1")
    ch2 = store.get_bank_transaction("b_ch2")
    assert ch1 is not None
    assert ch1.expense_type == "CC Payment"
    assert ch1.eligible_expense is EligibilityStatus.EXCLUDED
    assert ch2 is not None
    assert ch2.expense_type == "Credit Card (Chase #2)"
    assert ch2.eligible_expense is EligibilityStatus.DISCRETIONARY


def test_unreviewed_count_cross_year_visibility(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """When latest year has 0 unreviewed rows, Transactions links to other years with unreviewed."""
    client, db_path, _csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    store.insert_bank_transactions(
        [
            BankTransaction(
                id="y26_reviewed",
                tax_year=2026,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 1, 10),
                description="TRADER JOES",
                withdrawals_usd=Decimal("100.00"),
                expense_type="Groceries",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="y25_unrev",
                tax_year=2025,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 11, 15),
                description="MYSTERY MERCHANT",
                withdrawals_usd=Decimal("75.00"),
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
        ]
    )

    tx_page = client.get("/expenses/transactions")
    assert tx_page.status_code == 200
    assert "Needs Review (2026)" in tx_page.text
    assert "Other years:" in tx_page.text
    assert "/expenses/transactions?year=2025&amp;eligible=Unreviewed" in tx_page.text
    assert "2025 (1)" in tx_page.text

    imp_page = client.get("/expenses/import")
    assert imp_page.status_code == 200
    assert "Unreviewed Withdrawals (All Years)" in imp_page.text
    assert "/expenses/transactions?year=all&amp;eligible=Unreviewed" in imp_page.text


def test_ajax_autosave_compact_grid_and_apply_similar_without_or_with_rule(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """AJAX auto-save suggests similar rows across accounts; supports apply-only & rule update."""
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    store.insert_bank_transactions(
        [
            BankTransaction(
                id="m1",
                tax_year=2026,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, 2, 1),
                description="COSTCO WHSE #0421",
                withdrawals_usd=Decimal("150.00"),
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
            BankTransaction(
                id="m2",
                tax_year=2026,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 2, 14),
                description="COSTCO WHSE #0999",
                withdrawals_usd=Decimal("225.50"),
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
            BankTransaction(
                id="m3",
                tax_year=2026,
                source_bank="citi_card",
                account_name="Citi Double",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, 3, 1),
                description="COSTCO WHSE #0421",
                withdrawals_usd=Decimal("90.00"),
                expense_type="Shopping",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
                is_manual_override=True,
            ),
            BankTransaction(
                id="d1",
                tax_year=2026,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 2, 20),
                description="EMPLOYER PAYROLL",
                deposits_usd=Decimal("4200.00"),
                deposit_type="Paycheck",
                eligible_deposit=DepositEligibility.YES,
            ),
        ]
    )

    # Compact grid: folded Deposit/Refund column, category defaults, floating tray, strict CSP
    grid = client.get("/expenses/transactions?year=2026")
    assert grid.status_code == 200
    assert "Deposit / Refund" not in grid.text
    assert "Category / Income" in grid.text
    assert "data-category-defaults=" in grid.text
    assert 'id="tx-floating-tray"' in grid.text
    assert 'id="kpi-unreviewed-count"' in grid.text
    assert "tx-deposit-controls" in grid.text
    assert "style=" not in grid.text.lower()
    assert "onclick=" not in grid.text.lower()

    # 1. AJAX auto-save on m1 -> returns JSON with cross-account similar rows (m2 + manual m3)
    ajax_headers = {"Accept": "application/json", "X-Requested-With": "fetch"}
    upd = client.post(
        "/expenses/transactions/m1/update",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "expense_type": "Groceries",
            "eligible_expense": "Fixed",
            "deposit_type": "",
            "eligible_deposit": "",
            "comments": "",
        },
        headers=ajax_headers,
    )
    assert upd.status_code == 200
    payload = upd.json()
    assert payload["ok"] is True
    assert payload["tx"]["expense_type"] == "Groceries"
    assert payload["tx"]["eligible_expense"] == "Fixed"
    assert payload["unreviewed_count"] == 1
    sugg = payload["suggestion"]
    assert sugg is not None
    assert sugg["pattern"] == "COSTCO WHSE"
    assert sugg["matching_count"] == 2
    assert sugg["non_manual_count"] == 1
    assert sugg["manual_count"] == 1
    assert sugg["existing_rule_id"] is None

    # AJAX update must NOT leave a stale top-of-page session banner
    recheck = client.get("/expenses/transactions?year=2026")
    assert "Create Auto-Rule?" not in recheck.text

    # 2. Live preview endpoint respects same-bank scope
    prev_all = client.get(
        "/expenses/transactions/similar-preview",
        params={
            "pattern": "COSTCO WHSE",
            "direction": "withdrawal",
            "expense_type": "Groceries",
            "eligible_expense": "Fixed",
            "exclude_tx_id": "m1",
        },
    )
    assert prev_all.status_code == 200
    assert prev_all.json()["matching_count"] == 2

    prev_bank = client.get(
        "/expenses/transactions/similar-preview",
        params={
            "pattern": "COSTCO WHSE",
            "direction": "withdrawal",
            "source_bank": "sfcu",
            "expense_type": "Groceries",
            "eligible_expense": "Fixed",
            "exclude_tx_id": "m1",
        },
    )
    assert prev_bank.status_code == 200
    assert prev_bank.json()["matching_count"] == 1

    # 3. Apply to similar rows WITHOUT creating a rule (include_manual=false skips manual m3)
    apply_no_rule = client.post(
        "/expenses/transactions/apply-similar",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "patterns": ["COSTCO WHSE"],
            "direction": "withdrawal",
            "expense_type": "Groceries",
            "eligible_expense": "Fixed",
            "save_rule": "false",
            "include_manual": "false",
            "exclude_tx_ids": ["m1"],
        },
        headers=ajax_headers,
    )
    assert apply_no_rule.status_code == 200
    nr = apply_no_rule.json()
    assert nr["ok"] is True
    assert nr["save_rule"] is False
    assert nr["updated_count"] == 1
    assert nr["unreviewed_count"] == 0
    assert [r["id"] for r in nr["updated_rows"]] == ["m2"]
    assert store.list_categorization_rules() == []

    m2_after = store.get_bank_transaction("m2")
    m3_after = store.get_bank_transaction("m3")
    assert m2_after is not None and m2_after.expense_type == "Groceries"
    assert m2_after.eligible_expense is EligibilityStatus.FIXED
    assert m3_after is not None and m3_after.expense_type == "Shopping"

    # 4. Apply & Save Rule with include_manual=true -> saves rule AND updates m3
    apply_with_rule = client.post(
        "/expenses/transactions/apply-similar",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "patterns": ["COSTCO WHSE"],
            "direction": "withdrawal",
            "expense_type": "Groceries",
            "eligible_expense": "Fixed",
            "save_rule": "true",
            "include_manual": "true",
        },
        headers=ajax_headers,
    )
    assert apply_with_rule.status_code == 200
    wr = apply_with_rule.json()
    assert wr["ok"] is True
    assert wr["rules_saved"] == 1
    assert len(store.list_categorization_rules()) == 1
    rule_id = store.list_categorization_rules()[0].id
    m3_final = store.get_bank_transaction("m3")
    assert m3_final is not None and m3_final.expense_type == "Groceries"

    # 5. Re-editing m1 detects existing_rule_id and updates the rule in-place without duplicating
    upd2 = client.post(
        "/expenses/transactions/m1/update",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "expense_type": "Shopping",
            "eligible_expense": "Discretionary",
            "deposit_type": "",
            "eligible_deposit": "",
            "comments": "",
        },
        headers=ajax_headers,
    )
    sugg2 = upd2.json()["suggestion"]
    assert sugg2 is not None
    assert sugg2["existing_rule_id"] == rule_id

    upd_rule = client.post(
        "/expenses/transactions/apply-similar",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "patterns": ["COSTCO WHSE"],
            "existing_rule_ids": [rule_id],
            "direction": "withdrawal",
            "expense_type": "Shopping",
            "eligible_expense": "Discretionary",
            "save_rule": "true",
            "include_manual": "true",
        },
        headers=ajax_headers,
    )
    assert upd_rule.status_code == 200
    ur = upd_rule.json()
    assert ur["rules_updated"] == 1
    assert ur["rules_saved"] == 0
    rules_after = store.list_categorization_rules()
    assert len(rules_after) == 1
    assert rules_after[0].id == rule_id
    assert rules_after[0].expense_type == "Shopping"


def test_ajax_bulk_update_autofills_unreviewed_and_suggests_similar_rows_without_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Bulk update auto-fills Unreviewed spend type and suggests similar rows across patterns."""
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    store.insert_bank_transactions(
        [
            BankTransaction(
                id="b1",
                tax_year=2026,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, 1, 5),
                description="TRADER JOES #0104",
                withdrawals_usd=Decimal("82.00"),
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
            BankTransaction(
                id="b2",
                tax_year=2026,
                source_bank="sfcu",
                account_name="SFCU Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2026, 1, 12),
                description="SAFEWAY STORE 0441",
                withdrawals_usd=Decimal("64.50"),
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
            # Unselected similar rows (no rules exist in DB!)
            BankTransaction(
                id="b3",
                tax_year=2026,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, 2, 5),
                description="TRADER JOES #0104",
                withdrawals_usd=Decimal("91.00"),
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
            BankTransaction(
                id="b4",
                tax_year=2026,
                source_bank="citi_card",
                account_name="Citi",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2026, 2, 18),
                description="SAFEWAY STORE 0882",
                withdrawals_usd=Decimal("55.25"),
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
        ]
    )

    ajax_headers = {"Accept": "application/json", "X-Requested-With": "fetch"}
    # Bulk-tag b1 + b2 with Expense Type only -> auto-fills Spend Type = Fixed on Unreviewed rows
    bulk = client.post(
        "/expenses/transactions/bulk",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "bulk_action": "tag",
            "tx_ids": ["b1", "b2"],
            "bulk_expense_type": "Groceries",
            "bulk_eligible_expense": "",
        },
        headers=ajax_headers,
    )
    assert bulk.status_code == 200
    data = bulk.json()
    assert data["ok"] is True
    assert data["updated_count"] == 2
    assert data["unreviewed_count"] == 2
    for row_patch in data["updated_rows"]:
        assert row_patch["expense_type"] == "Groceries"
        assert row_patch["eligible_expense"] == "Fixed"

    # Both unselected merchant patterns are suggested even with 0 rules in DB
    assert store.list_categorization_rules() == []
    suggs = data["suggestions"]
    suggested_patterns = {s["pattern"] for s in suggs}
    assert "TRADER JOES" in suggested_patterns
    assert "SAFEWAY STORE" in suggested_patterns

    # Apply multi-pattern suggestion WITHOUT saving rules
    multi_apply = client.post(
        "/expenses/transactions/apply-similar",
        data={
            "csrf_token": csrf,
            "return_qs": "year=2026",
            "patterns": ["TRADER JOES", "SAFEWAY STORE"],
            "direction": "withdrawal",
            "expense_type": "Groceries",
            "eligible_expense": "",
            "save_rule": "false",
            "exclude_tx_ids": ["b1", "b2"],
        },
        headers=ajax_headers,
    )
    assert multi_apply.status_code == 200
    mdata = multi_apply.json()
    assert mdata["ok"] is True
    assert mdata["updated_count"] == 2
    assert mdata["unreviewed_count"] == 0
    assert store.list_categorization_rules() == []
    for tid in ("b3", "b4"):
        tx = store.get_bank_transaction(tid)
        assert tx is not None
        assert tx.expense_type == "Groceries"
        assert tx.eligible_expense is EligibilityStatus.FIXED


def test_nested_category_report_summary_yoy_custom_groups_and_security_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Nested report renders Spend Type -> Group -> Subcategory on Summary & YoY with group CRUD."""
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    store.insert_bank_transactions(
        [
            BankTransaction(
                id="nc24_h",
                tax_year=2024,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2024, 2, 1),
                description="MORTGAGE",
                withdrawals_usd=Decimal("24000.00"),
                expense_type="Housing",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="nc25_h",
                tax_year=2025,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 2, 1),
                description="MORTGAGE",
                withdrawals_usd=Decimal("24000.00"),
                expense_type="Housing",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="nc25_pt",
                tax_year=2025,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 4, 1),
                description="COUNTY TAX",
                withdrawals_usd=Decimal("6000.00"),
                expense_type="Property Tax",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="nc25_gas",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 5, 1),
                description="SHELL",
                withdrawals_usd=Decimal("1200.00"),
                expense_type="Gas / Auto",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="nc25_reg",
                tax_year=2025,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 6, 1),
                description="CA DMV",
                withdrawals_usd=Decimal("300.00"),
                expense_type="Car Registration",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="nc25_hs",
                tax_year=2025,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 7, 1),
                description="LAWN CARE",
                withdrawals_usd=Decimal("900.00"),
                expense_type="Home Services",
                eligible_expense=EligibilityStatus.FIXED,
            ),
            BankTransaction(
                id="nc25_hi",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 8, 1),
                description="HOME DEPOT",
                withdrawals_usd=Decimal("1100.00"),
                expense_type="Home Improvement",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="nc25_din",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 9, 1),
                description="BISTRO",
                withdrawals_usd=Decimal("1500.00"),
                expense_type="Dining",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="nc25_maybe",
                tax_year=2025,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 10, 1),
                description="ZELLE FRIEND",
                withdrawals_usd=Decimal("425.00"),
                expense_type="3P Payment",
                eligible_expense=EligibilityStatus.MAYBE,
            ),
        ]
    )

    # Strict CSP and zero inline styles/onclick on both Summary & YoY; default scope is Upper Bound
    for url in ("/expenses/summary?year=2025", "/expenses/yoy"):
        resp = client.get(url)
        assert resp.status_code == 200
        assert "default-src 'self'" in resp.headers["content-security-policy"]
        assert "style=" not in resp.text.lower()
        assert "onclick=" not in resp.text.lower()
        assert "Nested Category" in resp.text
        assert "Max Spend (Fixed + Flexible + Maybe)" in resp.text
        assert "$30,000.00" in resp.text  # Fixed Housing = 24k + 6k
        assert "$1,500.00" in resp.text  # Fixed Car = 1.2k + 0.3k
        assert "$900.00" in resp.text  # Fixed Home Services (independent)
        assert "$1,100.00" in resp.text  # Discretionary Housing -> Home Improvement
        assert "Maybe" in resp.text
        assert "$425.00" in resp.text  # Maybe -> 3P Payment included by default
        assert "Customize Nested Category Groups" not in resp.text
        assert 'href="/expenses/categories"' in resp.text

    # Legacy /expenses/category-groups/* routes have been retired in favor of /expenses/categories/*
    for path in ("/expenses/category-groups/save", "/expenses/category-groups/reset"):
        resp = client.post(path, data={"csrf_token": csrf}, follow_redirects=False)
        assert resp.status_code == 404


def test_transactions_date_range_filter_and_trips_workflow_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Date-range filtering on Transactions + Trips CRUD & 1-click Travel re-tagging UI."""
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    store.insert_bank_transactions(
        [
            BankTransaction(
                id="ny_din_1",
                tax_year=2024,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2024, 12, 30),
                description="BALTHAZAR NYC",
                withdrawals_usd=Decimal("140.00"),
                expense_type="Dining",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="ny_uber_1",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 1, 2),
                description="UBER EWR AIRPORT",
                withdrawals_usd=Decimal("75.00"),
                expense_type="Transport",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="local_din_2",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 1, 15),
                description="HOME TOWN RAMEN",
                withdrawals_usd=Decimal("48.00"),
                expense_type="Dining",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="big_shop_1",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 2, 10),
                description="APPLE STORE LAPTOP",
                withdrawals_usd=Decimal("2200.00"),
                expense_type="Big Ticket Shopping",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="reg_shop_1",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 2, 14),
                description="TARGET",
                withdrawals_usd=Decimal("125.00"),
                expense_type="Shopping",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
        ]
    )

    # 1. Cross-year date-range filter on /expenses/transactions (without explicit year param)
    tx_resp = client.get("/expenses/transactions?date_from=2024-12-29&date_to=2025-01-03")
    assert tx_resp.status_code == 200
    assert "BALTHAZAR NYC" in tx_resp.text
    assert "UBER EWR AIRPORT" in tx_resp.text
    assert "HOME TOWN RAMEN" not in tx_resp.text
    assert 'name="date_from" value="2024-12-29"' in tx_resp.text
    assert 'name="date_to" value="2025-01-03"' in tx_resp.text

    # Filtered CSV export respects date_from / date_to
    csv_resp = client.get(
        "/expenses/export/transactions.csv?year=all&date_from=2024-12-29&date_to=2025-01-03"
    )
    assert csv_resp.status_code == 200
    assert "BALTHAZAR NYC" in csv_resp.text
    assert "UBER EWR AIRPORT" in csv_resp.text
    assert "HOME TOWN RAMEN" not in csv_resp.text

    # 2. Trips page strict CSP + CSRF protection
    trips_get = client.get("/expenses/trips")
    assert trips_get.status_code == 200
    assert "default-src 'self'" in trips_get.headers["content-security-policy"]
    assert "style=" not in trips_get.text.lower()
    assert "onclick=" not in trips_get.text.lower()
    for path in (
        "/expenses/trips/save",
        "/expenses/trips/fake/apply",
        "/expenses/trips/fake/delete",
        "/expenses/trips/fake/untag/ny_din_1",
    ):
        assert client.post(path, data={}, follow_redirects=False).status_code == 403

    # 3. Create a cross-year New Year's trip and verify 0 transactions are shown until tagged
    save_trip = client.post(
        "/expenses/trips/save",
        data={
            "csrf_token": csrf,
            "name": "NYE NYC",
            "location": "New York, NY",
            "start_date": "2024-12-29",
            "end_date": "2025-01-03",
            "notes": "Holiday trip",
        },
        follow_redirects=False,
    )
    assert save_trip.status_code == 303
    assert save_trip.headers["location"].startswith("/expenses/trips?trip=")

    trips = store.list_travel_trips()
    assert len(trips) == 1
    trip_id = trips[0].id

    # Navigating to Transactions for this trip shows ONLY tagged rows (0 before tagging!)
    before_tag_tx = client.get(f"/expenses/transactions?year=all&trip={trip_id}")
    assert before_tag_tx.status_code == 200
    assert "BALTHAZAR NYC" not in before_tag_tx.text
    assert "UBER EWR AIRPORT" not in before_tag_tx.text
    assert "No transactions are tagged to" in before_tag_tx.text

    review_page = client.get(f"/expenses/trips?trip={trip_id}")
    assert review_page.status_code == 200
    assert "style=" not in review_page.text.lower()
    assert "onclick=" not in review_page.text.lower()
    assert f"/expenses/transactions?year=all&amp;trip={trip_id}" in review_page.text
    assert "BALTHAZAR NYC" in review_page.text
    assert "UBER EWR AIRPORT" in review_page.text
    assert "HOME TOWN RAMEN" not in review_page.text
    assert "Travel Dining" in review_page.text
    assert "Travel Transport" in review_page.text

    # 4. Tag ONLY ny_din_1 first -> Transactions for trip shows ONLY ny_din_1 (not untagged Uber!)
    apply_one = client.post(
        f"/expenses/trips/{trip_id}/apply",
        data={
            "csrf_token": csrf,
            "trip_tx_id": ["ny_din_1"],
            "trip_cat_ny_din_1": "Travel Dining",
            "trip_elig_ny_din_1": "Discretionary",
        },
        follow_redirects=False,
    )
    assert apply_one.status_code == 303

    one_tagged_tx = client.get(f"/expenses/transactions?year=all&trip={trip_id}")
    assert one_tagged_tx.status_code == 200
    assert "BALTHAZAR NYC" in one_tagged_tx.text
    assert "UBER EWR AIRPORT" not in one_tagged_tx.text

    # CSV export scoped to trip includes ONLY tagged transactions
    trip_csv = client.get(f"/expenses/export/transactions.csv?year=all&trip={trip_id}")
    assert trip_csv.status_code == 200
    assert "BALTHAZAR NYC" in trip_csv.text
    assert "UBER EWR AIRPORT" not in trip_csv.text

    # Now tag ny_uber_1 as well, then test rename + untag
    apply_two = client.post(
        f"/expenses/trips/{trip_id}/apply",
        data={
            "csrf_token": csrf,
            "trip_tx_id": ["ny_uber_1"],
            "trip_cat_ny_uber_1": "Travel Transport",
            "trip_elig_ny_uber_1": "Discretionary",
        },
        follow_redirects=False,
    )
    assert apply_two.status_code == 303

    din_tx = store.get_bank_transaction("ny_din_1")
    uber_tx = store.get_bank_transaction("ny_uber_1")
    local_tx = store.get_bank_transaction("local_din_2")
    assert din_tx is not None and din_tx.expense_type == "Travel Dining"
    assert din_tx.is_manual_override is True
    assert "[Trip: NYE NYC]" in din_tx.comments
    assert uber_tx is not None and uber_tx.expense_type == "Travel Transport"
    assert "[Trip: NYE NYC]" in uber_tx.comments
    assert local_tx is not None and local_tx.expense_type == "Dining"

    # Rename trip -> updates [Trip: ...] tags and preserves /expenses/transactions?trip=...
    rename_resp = client.post(
        "/expenses/trips/save",
        data={
            "csrf_token": csrf,
            "trip_id": trip_id,
            "name": "NYC Holiday",
            "location": "New York, NY",
            "start_date": "2024-12-29",
            "end_date": "2025-01-03",
            "notes": "Holiday trip",
        },
        follow_redirects=False,
    )
    assert rename_resp.status_code == 303
    after_rename_tx = client.get(f"/expenses/transactions?year=all&trip={trip_id}")
    assert "BALTHAZAR NYC" in after_rename_tx.text
    assert "UBER EWR AIRPORT" in after_rename_tx.text

    # Untag ny_din_1 -> removed from trip's Transactions view while category stays intact
    untag_resp = client.post(
        f"/expenses/trips/{trip_id}/untag/ny_din_1",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert untag_resp.status_code == 303
    after_untag_tx = client.get(f"/expenses/transactions?year=all&trip={trip_id}")
    assert "BALTHAZAR NYC" not in after_untag_tx.text
    assert "UBER EWR AIRPORT" in after_untag_tx.text

    # 5. Summary 2025 nests Travel Transport under Travel and Big Ticket Shopping under Shopping
    sum_resp = client.get("/expenses/summary?year=2025")
    assert sum_resp.status_code == 200
    assert "$2,325.00" in sum_resp.text  # Shopping group = $2,200 Big Ticket + $125 Shopping
    assert "Big Ticket Shopping" in sum_resp.text
    assert "Travel Transport" in sum_resp.text

    # 6. Delete trip preserves already-applied transaction tags
    del_resp = client.post(
        f"/expenses/trips/{trip_id}/delete",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert del_resp.status_code == 303
    assert store.list_travel_trips() == []
    still_din = store.get_bank_transaction("ny_din_1")
    assert still_din is not None and still_din.expense_type == "Travel Dining"


def test_inline_suggestion_row_is_not_hidden_by_detail_row_css() -> None:
    """Regression: tr.detail-row { display: none } must not hide inline tx-suggest-row."""
    static_dir = Path(__file__).resolve().parents[1] / "src/centsibility/web/static"
    css_text = (static_dir / "style.css").read_text(encoding="utf-8")
    js_text = (static_dir / "transactions.js").read_text(encoding="utf-8")

    assert "detail-row is-open tx-suggest-row" in js_text
    assert "tr.tx-suggest-row {\n  display: table-row;\n}" in css_text
    assert ".tx-suggest-check[hidden] { display: none; }" in css_text


def test_amount_bounded_paypal_rule_ui_and_rerun(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Creating a Min/Max Amount rule via UI matches only that amount on rerun."""
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    # Seed starter rules (includes PAYPAL -> 3P Payment at priority 46)
    seed = client.post(
        "/expenses/rules/seed-starter",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert seed.status_code == 303

    store.insert_bank_transactions(
        [
            BankTransaction(
                id="pp_svc_1",
                tax_year=2025,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 3, 1),
                description="ACH Debit PAYPAL INST XFER",
                withdrawals_usd=Decimal("150.00"),
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
            BankTransaction(
                id="pp_other_1",
                tax_year=2025,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 3, 5),
                description="ACH Debit PAYPAL INST XFER",
                withdrawals_usd=Decimal("42.50"),
                eligible_expense=EligibilityStatus.UNREVIEWED,
            ),
        ]
    )

    # Add exact $150 PayPal rule at priority 40 (ahead of starter PAYPAL rule at priority 46)
    save_rule = client.post(
        "/expenses/rules/save",
        data={
            "csrf_token": csrf,
            "name": "PayPal House Cleaning",
            "priority": "40",
            "match_mode": "contains",
            "pattern": "PAYPAL",
            "account_kind": "bank",
            "direction": "withdrawal",
            "min_amount_usd": "150.00",
            "max_amount_usd": "150.00",
            "expense_type": "Home Services",
            "eligible_expense": "Fixed",
            "enabled": "true",
        },
        follow_redirects=False,
    )
    assert save_rule.status_code == 303

    import_page = client.get("/expenses/import")
    assert import_page.status_code == 200
    assert "style=" not in import_page.text.lower()
    assert "onclick=" not in import_page.text.lower()
    assert "= $150.00" in import_page.text

    # Re-run rules -> $150 becomes Home Services (Fixed), $42.50 becomes 3P Payment (Maybe)
    rerun = client.post(
        "/expenses/rules/rerun",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert rerun.status_code == 303

    svc_tx = store.get_bank_transaction("pp_svc_1")
    other_tx = store.get_bank_transaction("pp_other_1")
    assert svc_tx is not None
    assert svc_tx.expense_type == "Home Services"
    assert svc_tx.eligible_expense is EligibilityStatus.FIXED
    assert other_tx is not None
    assert other_tx.expense_type == "3P Payment"
    assert other_tx.eligible_expense is EligibilityStatus.MAYBE


def test_trip_prebooked_flights_hotels_ui_workflow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Trips Review surfaces pre-booked flights/Airbnbs and tags them into the trip."""
    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    store.insert_bank_transactions(
        [
            BankTransaction(
                id="pre_flt_1",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 3, 10),
                description="UNITED AIRLINES",
                issuer_category="Travel",
                withdrawals_usd=Decimal("920.00"),
                expense_type="Travel",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="pre_abnb_1",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 4, 2),
                description="AIRBNB * HMA123",
                withdrawals_usd=Decimal("1150.00"),
                expense_type="Travel",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
            BankTransaction(
                id="pre_tour_1",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, 5, 1),
                description="ALOHA KAYAK ADVENTURES",
                withdrawals_usd=Decimal("180.00"),
                expense_type="General",
                eligible_expense=EligibilityStatus.DISCRETIONARY,
            ),
        ]
    )

    save_resp = client.post(
        "/expenses/trips/save",
        data={
            "csrf_token": csrf,
            "name": "Maui Summer",
            "location": "Maui, Hawaii",
            "start_date": "2025-07-10",
            "end_date": "2025-07-17",
        },
        follow_redirects=False,
    )
    assert save_resp.status_code == 303
    trip_id = store.list_travel_trips()[0].id

    # Default 6-month lookback shows United & Airbnb (unchecked), not unrelated General kayak tour
    page = client.get(f"/expenses/trips?trip={trip_id}")
    assert page.status_code == 200
    assert "style=" not in page.text.lower()
    assert "onclick=" not in page.text.lower()
    assert "Pre-Booked Flights, Hotels" in page.text
    assert "UNITED AIRLINES" in page.text
    assert "AIRBNB * HMA123" in page.text
    assert "ALOHA KAYAK ADVENTURES" not in page.text

    # Searching by keyword surfaces the kayak tour too
    search_page = client.get(f"/expenses/trips?trip={trip_id}&lookback=180&pre_q=KAYAK")
    assert search_page.status_code == 200
    assert "ALOHA KAYAK ADVENTURES" in search_page.text

    # Tag United + Airbnb to Maui Summer
    tag_resp = client.post(
        f"/expenses/trips/{trip_id}/apply",
        data={
            "csrf_token": csrf,
            "lookback": "180",
            "anchor": "trip-prebooked",
            "trip_tx_id": ["pre_flt_1", "pre_abnb_1"],
            "trip_cat_pre_flt_1": "Travel",
            "trip_elig_pre_flt_1": "Discretionary",
            "trip_cat_pre_abnb_1": "Travel Lodging",
            "trip_elig_pre_abnb_1": "Discretionary",
        },
        follow_redirects=False,
    )
    assert tag_resp.status_code == 303
    assert "#trip-prebooked" in tag_resp.headers["location"]

    # Both now appear in Maui Summer's Tagged Transactions and total $2,070.00
    after_tx = client.get(f"/expenses/transactions?year=all&trip={trip_id}")
    assert after_tx.status_code == 200
    assert "UNITED AIRLINES" in after_tx.text
    assert "AIRBNB * HMA123" in after_tx.text
    assert "$2,070.00" in after_tx.text

    abnb = store.get_bank_transaction("pre_abnb_1")
    assert abnb is not None
    assert abnb.expense_type == "Travel Lodging"
    assert "[Trip: Maui Summer]" in abnb.comments


def test_transactions_server_side_sort_and_parent_category_filter_across_pages_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Sorting and parent-category filtering operate across ALL pages, not just current page."""
    client, db_path, _csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    # Create a 3-level subtree: Housing -> Home Maintenance -> Landscaping
    store.create_expense_category(
        name="Landscaping", parent_key="home maintenance", default_bucket=EligibilityStatus.FIXED
    )

    # Seed 120 transactions across 3 pages (per_page=50):
    # - 117 middle Grocery rows (March-June, amounts $50.00..$166.00)
    # - 1 earliest Housing row on Jan 1 with huge amount $9,999.00 and description "AAA MORTGAGE"
    # - 1 Home Maintenance row on Jan 2 with description "MMM HANDYMAN" ($400.00)
    # - 1 Landscaping row on Jan 3 with smallest withdrawal $1.00 and description "ZZZ YARD"
    txs: list[BankTransaction] = [
        BankTransaction(
            id="tx_housing_direct",
            tax_year=2025,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2025, 1, 1),
            description="AAA MORTGAGE",
            withdrawals_usd=Decimal("9999.00"),
            expense_type="Housing",
            eligible_expense=EligibilityStatus.FIXED,
        ),
        BankTransaction(
            id="tx_maint_child",
            tax_year=2025,
            source_bank="sfcu",
            account_name="Checking",
            account_kind=AccountKind.BANK,
            tx_date=date(2025, 1, 2),
            description="MMM HANDYMAN",
            withdrawals_usd=Decimal("400.00"),
            expense_type="Home Maintenance",
            eligible_expense=EligibilityStatus.FIXED,
        ),
        BankTransaction(
            id="tx_land_grandchild",
            tax_year=2025,
            source_bank="chase_card",
            account_name="Sapphire",
            account_kind=AccountKind.CREDIT_CARD,
            tx_date=date(2025, 1, 3),
            description="ZZZ YARD",
            withdrawals_usd=Decimal("1.00"),
            expense_type="Landscaping",
            eligible_expense=EligibilityStatus.FIXED,
        ),
    ]
    for i in range(117):
        month = 2 + (i // 28)
        day = 1 + (i % 28)
        txs.append(
            BankTransaction(
                id=f"tx_groc_{i:03d}",
                tax_year=2025,
                source_bank="chase_card",
                account_name="Sapphire",
                account_kind=AccountKind.CREDIT_CARD,
                tx_date=date(2025, month, day),
                description=f"GROCERY STORE {i:03d}",
                withdrawals_usd=Decimal(f"{50 + i}.00"),
                expense_type="Groceries",
                eligible_expense=EligibilityStatus.FIXED,
            )
        )
    store.insert_bank_transactions(txs)

    # Default sort (date desc) on page 1 (per_page=50) does NOT contain Jan 1-3 rows
    p1_default = client.get("/expenses/transactions?year=2025&per_page=50&page=1")
    assert p1_default.status_code == 200
    assert "style=" not in p1_default.text.lower()
    assert "onclick=" not in p1_default.text.lower()
    assert "server-sortable" in p1_default.text
    assert "AAA MORTGAGE" not in p1_default.text
    assert "ZZZ YARD" not in p1_default.text

    # Sort by description ASC across all 120 rows -> AAA MORTGAGE is #1 on page 1!
    p1_desc_asc = client.get(
        "/expenses/transactions?year=2025&per_page=50&sort=description&dir=asc&page=1"
    )
    assert p1_desc_asc.status_code == 200
    assert "AAA MORTGAGE" in p1_desc_asc.text
    assert "ZZZ YARD" not in p1_desc_asc.text
    # Pagination Next link preserves sort=description&dir=asc
    assert "sort=description" in p1_desc_asc.text
    assert "dir=asc" in p1_desc_asc.text

    # Sort by description DESC -> ZZZ YARD is #1 on page 1!
    p1_desc_desc = client.get(
        "/expenses/transactions?year=2025&per_page=50&sort=description&dir=desc&page=1"
    )
    assert p1_desc_desc.status_code == 200
    assert "ZZZ YARD" in p1_desc_desc.text
    assert "AAA MORTGAGE" not in p1_desc_desc.text

    # Sort by amount ASC (signed: -$9,999.00 is smallest signed amount = largest withdrawal!)
    p1_amt_asc = client.get(
        "/expenses/transactions?year=2025&per_page=50&sort=amount&dir=asc&page=1"
    )
    assert p1_amt_asc.status_code == 200
    assert "AAA MORTGAGE" in p1_amt_asc.text
    assert "ZZZ YARD" not in p1_amt_asc.text

    # Sort by amount DESC -> -$1.00 (ZZZ YARD) is first on page 1!
    p1_amt_desc = client.get(
        "/expenses/transactions?year=2025&per_page=50&sort=amount&dir=desc&page=1"
    )
    assert p1_amt_desc.status_code == 200
    assert "ZZZ YARD" in p1_amt_desc.text
    assert "AAA MORTGAGE" not in p1_amt_desc.text

    # Filtering by parent category "Housing" includes Housing + Home Maintenance + Landscaping!
    parent_filter = client.get("/expenses/transactions?year=2025&expense_type=Housing")
    assert parent_filter.status_code == 200
    assert "AAA MORTGAGE" in parent_filter.text
    assert "MMM HANDYMAN" in parent_filter.text
    assert "ZZZ YARD" in parent_filter.text
    assert "GROCERY STORE 000" not in parent_filter.text
    assert "Exact Category Only" in parent_filter.text

    # Exact category toggle matches ONLY exact Housing rows
    exact_filter = client.get("/expenses/transactions?year=2025&expense_type=Housing&exact_cat=1")
    assert exact_filter.status_code == 200
    assert "AAA MORTGAGE" in exact_filter.text
    assert "MMM HANDYMAN" not in exact_filter.text
    assert "ZZZ YARD" not in exact_filter.text
    assert "Include Subcategories" in exact_filter.text

    # CSV export honors parent category filter & sort order
    csv_resp = client.get(
        "/expenses/export/transactions.csv?year=2025&expense_type=Housing&sort=description&dir=asc"
    )
    assert csv_resp.status_code == 200
    lines = csv_resp.text.strip().splitlines()
    assert len(lines) == 4  # header + 3 Housing subtree rows
    assert "AAA MORTGAGE" in lines[1]
    assert "MMM HANDYMAN" in lines[2]
    assert "ZZZ YARD" in lines[3]


def test_categories_page_tree_crud_rename_merge_delete_and_cycle_guard_ui(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Dedicated Categories page supports full arbitrary-depth tree CRUD with strict security."""
    from centsibility.storage.models import (
        AnnualReconciliationItem,
        CategorizationRule,
        ReconciliationBucketKind,
        ReconciliationSourceMode,
        RuleDirection,
    )

    client, db_path, csrf = _make_auth_client(monkeypatch, tmp_path)
    store = CentsibilityStore(db_path=db_path)

    # Dedicated page & nav links exist with strict CSP and zero inline style/onclick
    cat_page = client.get("/expenses/categories")
    assert cat_page.status_code == 200
    assert "default-src 'self'" in cat_page.headers["content-security-policy"]
    assert "style=" not in cat_page.text.lower()
    assert "onclick=" not in cat_page.text.lower()
    assert "Categories &amp; Hierarchy" in cat_page.text

    imp_page = client.get("/expenses/import")
    assert 'href="/expenses/categories"' in imp_page.text

    # CSRF enforced on all 6 category CRUD endpoints
    for endpoint in (
        "/expenses/categories/create",
        "/expenses/categories/save-tree",
        "/expenses/categories/update",
        "/expenses/categories/merge",
        "/expenses/categories/delete",
        "/expenses/categories/reset",
    ):
        assert client.post(endpoint, data={}, follow_redirects=False).status_code == 403

    # Create 3-level nested category: Housing -> Home Maintenance -> Outdoor -> Landscaping
    r1 = client.post(
        "/expenses/categories/create",
        data={
            "csrf_token": csrf,
            "name": "Outdoor",
            "parent_key": "home maintenance",
            "default_bucket": "Fixed",
        },
        follow_redirects=False,
    )
    assert r1.status_code == 303
    r2 = client.post(
        "/expenses/categories/create",
        data={
            "csrf_token": csrf,
            "name": "Landscaping",
            "parent_key": "outdoor",
            "default_bucket": "Discretionary",
        },
        follow_redirects=False,
    )
    assert r2.status_code == 303

    # Verify Landscaping appears in Transactions dropdown and custom default bucket is active
    tx_page = client.get("/expenses/transactions?year=all")
    assert "Landscaping" in tx_page.text
    assert store.get_category_default_buckets()["landscaping"] is EligibilityStatus.DISCRETIONARY

    # Cycle protection rejects nesting Housing under Landscaping
    cyc = client.post(
        "/expenses/categories/update",
        data={
            "csrf_token": csrf,
            "old_key": "housing",
            "new_name": "Housing",
            "parent_key": "landscaping",
            "default_bucket": "Fixed",
        },
        follow_redirects=True,
    )
    assert cyc.status_code == 200
    assert "Circular category nesting" in cyc.text

    # Seed transaction, rule, and reconciliation item referencing Landscaping
    store.insert_bank_transactions(
        [
            BankTransaction(
                id="cat_tx_1",
                tax_year=2025,
                source_bank="sfcu",
                account_name="Checking",
                account_kind=AccountKind.BANK,
                tx_date=date(2025, 5, 10),
                description="GREEN LAWN PRO",
                withdrawals_usd=Decimal("450.00"),
                expense_type="Landscaping",
                eligible_expense=EligibilityStatus.FIXED,
            )
        ]
    )
    store.upsert_categorization_rule(
        CategorizationRule(
            id="cat_rule_1",
            name="Green Lawn",
            priority=50,
            direction=RuleDirection.WITHDRAWAL,
            pattern="GREEN LAWN",
            expense_type="Landscaping",
            eligible_expense=EligibilityStatus.FIXED,
        )
    )
    store.upsert_reconciliation_item(
        AnnualReconciliationItem(
            id="cat_recon_1",
            tax_year=2025,
            label="Yard",
            bucket_kind=ReconciliationBucketKind.CATEGORY,
            source_mode=ReconciliationSourceMode.LINKED_EXPENSE_TYPE,
            linked_expense_type="Landscaping",
        )
    )

    # Rename Landscaping -> Yard Care (cascades to tx, rule, recon!)
    ren = client.post(
        "/expenses/categories/update",
        data={
            "csrf_token": csrf,
            "old_key": "landscaping",
            "new_name": "Yard Care",
            "parent_key": "outdoor",
            "default_bucket": "Fixed",
        },
        follow_redirects=True,
    )
    assert ren.status_code == 200
    assert "Cascaded rename to 1 transaction(s), 1 rule(s), 1 reconciliation bucket(s)" in ren.text
    assert store.get_bank_transaction("cat_tx_1").expense_type == "Yard Care"  # type: ignore[union-attr]
    assert store.get_categorization_rule("cat_rule_1").expense_type == "Yard Care"  # type: ignore[union-attr]
    assert store.list_reconciliation_items(2025)[0].linked_expense_type == "Yard Care"

    # Annual Summary reflects the 4-level tree: Housing -> Home Maintenance -> Outdoor -> Yard Care
    sum_page = client.get("/expenses/summary?year=2025")
    assert sum_page.status_code == 200
    assert "Housing" in sum_page.text
    assert "Home Maintenance" in sum_page.text
    assert "Outdoor" in sum_page.text
    assert "Yard Care" in sum_page.text
    assert "$450.00" in sum_page.text

    # Merge Yard Care into Home Maintenance (cascades tx, rule, recon)
    mrg = client.post(
        "/expenses/categories/merge",
        data={
            "csrf_token": csrf,
            "source_key": "yard care",
            "target_key": "home maintenance",
        },
        follow_redirects=True,
    )
    assert mrg.status_code == 200
    assert "Merged" in mrg.text
    assert store.get_bank_transaction("cat_tx_1").expense_type == "Home Maintenance"  # type: ignore[union-attr]
    assert store.get_categorization_rule("cat_rule_1").expense_type == "Home Maintenance"  # type: ignore[union-attr]
    assert store.list_reconciliation_items(2025)[0].linked_expense_type == "Home Maintenance"

    # Delete unused Outdoor category directly
    del_unused = client.post(
        "/expenses/categories/delete",
        data={"csrf_token": csrf, "source_key": "outdoor"},
        follow_redirects=True,
    )
    assert del_unused.status_code == 200
    assert "Deleted category" in del_unused.text
    assert "Outdoor" in del_unused.text
    assert "outdoor" not in store.list_expense_categories()

    # Deleting an in-use category without uncategorize fails safely
    del_used_fail = client.post(
        "/expenses/categories/delete",
        data={"csrf_token": csrf, "source_key": "home maintenance"},
        follow_redirects=True,
    )
    assert del_used_fail.status_code == 200
    assert "referenced by 1 transaction(s)" in del_used_fail.text

    # Reset restores built-in defaults
    rst = client.post(
        "/expenses/categories/reset",
        data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert rst.status_code == 303
    assert store.list_expense_categories() == {}
