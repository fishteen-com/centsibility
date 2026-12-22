"""Tests for OSS first-run auth, demo loader, v2 JSON APIs, and Amex/BofA/Apple Card CSV parsers."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from centsibility.ingestion.bank_csv import BankCsvFormat, parse_bank_csv
from centsibility.main import create_app


def test_first_run_auth_demo_load_and_v2_apis(tmp_path: Path, monkeypatch) -> None:
    empty_secrets = tmp_path / "empty_secrets"
    empty_secrets.mkdir()
    monkeypatch.setenv("SECRETS_DIR", str(empty_secrets))
    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(tmp_path / "oss.db"))
    monkeypatch.setenv("SECURE_COOKIES", "false")

    app = create_app()
    client = TestClient(app, base_url="http://testserver")

    # 1. Public auth status starts uninitialized and returns a CSRF token
    st = client.get("/api/auth/status")
    assert st.status_code == 200
    st_json = st.json()
    assert st_json["initialized"] is False
    csrf = st_json["csrf_token"]
    assert csrf

    # 2. First-run passphrase setup succeeds and authenticates session
    setup_res = client.post(
        "/api/auth/setup",
        json={"passphrase": "correct-horse-battery-staple"},
        headers={"Origin": "http://testserver", "X-CSRF-Token": csrf},
    )
    assert setup_res.status_code == 200
    setup_json = setup_res.json()
    assert setup_json["status"] == "initialized"
    csrf = setup_json["csrf_token"]

    # 3. Duplicate setup is rejected with 409
    dup = client.post(
        "/api/auth/setup",
        json={"passphrase": "another-passphrase-123"},
        headers={"Origin": "http://testserver", "X-CSRF-Token": csrf},
    )
    assert dup.status_code == 409

    # 4. States endpoint returns all 50 states + DC
    states_res = client.get("/api/states")
    assert states_res.status_code == 200
    assert len(states_res.json()) == 51

    # 5. Demo loader populates profile, accounts, lots, positions, spending, properties, and streams
    demo_res = client.post(
        "/api/demo/load",
        headers={"Origin": "http://testserver", "X-CSRF-Token": csrf},
    )
    assert demo_res.status_code == 200
    body = demo_res.json()
    assert body["status"] == "loaded"
    assert body["accounts"] == 5
    assert body["lots"] == 6
    assert body["positions"] == 6
    assert body["properties"] == 1
    assert body["income_streams"] == 1

    # 6. Properties & Income Streams JSON APIs list & delete cleanly
    props = client.get("/api/properties").json()
    assert len(props) == 1
    assert props[0]["id"] == "demo_home"

    streams = client.get("/api/income-streams").json()
    assert len(streams) == 1

    del_res = client.delete(
        "/api/income-streams/demo_consulting",
        headers={"Origin": "http://testserver", "X-CSRF-Token": csrf},
    )
    assert del_res.status_code == 200
    assert len(client.get("/api/income-streams").json()) == 0


def test_demo_readonly_mode_auto_seeds_and_blocks_mutations(
    tmp_path: Path, monkeypatch
) -> None:
    empty_secrets = tmp_path / "empty_secrets"
    empty_secrets.mkdir()
    monkeypatch.setenv("SECRETS_DIR", str(empty_secrets))
    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(tmp_path / "readonly_demo.db"))
    monkeypatch.setenv("SECURE_COOKIES", "false")
    monkeypatch.setenv("DEMO_READONLY", "true")

    app = create_app()
    client = TestClient(app, base_url="http://testserver")

    # Zero-login access lands directly on populated dashboard, portfolio, withdrawals, simulations
    dash = client.get("/")
    assert dash.status_code == 200
    assert "Live Read-Only Demo" in dash.text
    assert "Prop 13" not in dash.text
    assert "System check:" not in dash.text

    port = client.get("/portfolio")
    assert port.status_code == 200
    assert "No Itemized Holdings Yet" not in port.text
    assert "VTI" in port.text

    wd = client.get("/withdrawals")
    assert wd.status_code == 200
    assert "LOT-2024-A" in wd.text
    assert "Covered CA" not in wd.text
    assert "California FTB" not in wd.text

    sims = client.get("/simulations")
    assert sims.status_code == 200
    assert "Foreign Rental USD CF StdDev" not in sims.text

    # Mutating API routes are blocked with 403
    blocked_api = client.post("/api/demo/clear", headers={"Origin": "http://testserver"})
    assert blocked_api.status_code == 403

    # Mutating HTML routes redirect with read-only flash message
    blocked_form = client.post(
        "/demo/clear",
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert blocked_form.status_code == 303

    # Session-only what-if recalculation remains allowed
    csrf = client.get("/api/auth/status").json()["csrf_token"]
    what_if = client.post(
        "/scenarios/update",
        data={"csrf_token": csrf, "next_path": "/simulations", "cash_buffer_months": "18"},
        headers={"Origin": "http://testserver"},
        follow_redirects=False,
    )
    assert what_if.status_code == 303


def test_amex_bofa_and_apple_card_csv_auto_detection() -> None:
    amex_csv = (
        "Date,Description,Card Member,Account #,Amount\n"
        "03/15/2026,WHOLE FOODS MARKET,JANE DOE,-12345,84.50\n"
        "03/20/2026,ONLINE PAYMENT - THANK YOU,JANE DOE,-12345,-500.00\n"
    )
    amex = parse_bank_csv(amex_csv)
    assert amex.detected_format is BankCsvFormat.AMEX
    assert len(amex.transactions) == 2
    assert amex.transactions[0].withdrawals_usd == Decimal("84.50")

    bofa_csv = (
        "Posted Date,Reference Number,Payee,Address,Amount\n"
        "04/01/2026,123456,TRADER JOES,AUSTIN TX,-62.30\n"
    )
    bofa = parse_bank_csv(bofa_csv)
    assert bofa.detected_format is BankCsvFormat.BOFA
    assert len(bofa.transactions) == 1
    assert bofa.transactions[0].withdrawals_usd == Decimal("62.30")

    apple_csv = (
        "Transaction Date,Clearing Date,Description,Merchant,"
        "Category,Type,Amount (USD),Purchased By\n"
        "05/10/2026,05/11/2026,BLUE BOTTLE COFFEE,Blue Bottle,Food & Drink,Purchase,6.75,Jane\n"
    )
    apple = parse_bank_csv(apple_csv)
    assert apple.detected_format is BankCsvFormat.APPLE_CARD
    assert len(apple.transactions) == 1
    assert apple.transactions[0].withdrawals_usd == Decimal("6.75")
