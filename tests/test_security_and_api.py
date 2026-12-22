"""Phase 6 security baseline, auth, CSRF, cookie flags, web UI, and 1-click export tests."""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest
from fastapi.testclient import TestClient

from centsibility.config import TaxBucket, load_config
from centsibility.main import create_app
from centsibility.security.auth import LoginRateLimiter
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    ProfileState,
    SpendingMode,
    SpendingState,
    UiAccount,
    UiTaxLot,
)
from scripts.generate_fixtures import (
    DEV_SYNTHETIC_UI_PASSPHRASE,
    generate_all_fixtures,
)
from tests._helpers import extract_csrf as _extract_csrf


def _seed_sqlite_from_synthetic(db_path: Path, config_path: Path) -> CentsibilityStore:
    cfg = load_config(config_path)
    store = CentsibilityStore(db_path)
    store.save_profile(
        ProfileState(
            household=cfg.household,
            primary_residence_ca=cfg.primary_residence_ca,
            foreign_rental_properties=list(cfg.foreign_rental_properties),
            aca_covered_ca=cfg.aca_covered_ca,
            retirement_strategy=cfg.retirement_strategy,
            simulation_assumptions=cfg.simulation_assumptions,
        )
    )
    balances_by_bucket = {
        TaxBucket.CASH_TREASURY: Decimal("220000.00"),
        TaxBucket.TAXABLE_BROKERAGE: Decimal("250000.00"),
        TaxBucket.TRADITIONAL_401K: Decimal("820000.00"),
        TaxBucket.TRADITIONAL_IRA: Decimal("410000.00"),
        TaxBucket.ROTH_IRA: Decimal("265000.00"),
        TaxBucket.ROTH_401K: Decimal("120000.00"),
        TaxBucket.HSA: Decimal("64000.00"),
    }
    first_taxable_id: str | None = None
    for idx, acct in enumerate(cfg.accounts):
        if acct.tax_bucket is TaxBucket.TAXABLE_BROKERAGE and first_taxable_id is None:
            first_taxable_id = acct.id
        store.upsert_account(
            UiAccount(
                id=acct.id,
                name=acct.name,
                owner_id=acct.owner_id,
                tax_bucket=acct.tax_bucket,
                balance_usd=balances_by_bucket[acct.tax_bucket],
                lot_selection_strategy=acct.lot_selection_strategy,
                ca_treasury_exempt_pct=acct.ca_treasury_exempt_pct,
                dividend_yield=acct.dividend_yield,
                qualified_dividend_ratio=acct.qualified_dividend_ratio,
                rule_of_55_eligible=acct.rule_of_55_eligible,
                original_contributions_usd=acct.original_contributions_usd,
                conversion_cohorts=list(acct.conversion_cohorts),
                ca_hsa_cost_basis_usd=acct.ca_hsa_cost_basis_usd,
                annual_turnover_gain_rate=acct.annual_turnover_gain_rate,
                unreimbursed_medical_receipts_usd=acct.unreimbursed_medical_receipts_usd,
                asset_class_weights=dict(acct.asset_class_weights),
            ),
            sort_order=idx,
        )
    if first_taxable_id is not None:
        store.upsert_lot(
            UiTaxLot(
                id="lot_vti_1",
                account_id=first_taxable_id,
                symbol="VTI",
                acquired_date=date(2020, 3, 15),
                quantity=Decimal("1000"),
                cost_basis_usd=Decimal("180000.00"),
                current_price_usd=Decimal("280.00"),
                current_value_usd=Decimal("280000.00"),
            )
        )
    store.save_spending(
        SpendingState(
            mode=SpendingMode.ESTIMATOR,
            monthly_essential_usd=Decimal("2800.00"),
            monthly_healthcare_usd=Decimal("400.00"),
            monthly_discretionary_usd=Decimal("1500.00"),
            monthly_ends_at_retirement_usd=Decimal("300.00"),
        )
    )
    return store


def _make_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    secure_cookies: bool = False,
) -> TestClient:
    manifest = generate_all_fixtures(tmp_path / "sec_app", seed=2026, with_docker_secrets=True)
    assert manifest.secrets_dir is not None
    db_path = tmp_path / "app" / "centsibility.db"
    _seed_sqlite_from_synthetic(db_path, manifest.config_path)
    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(db_path))
    monkeypatch.setenv("SECRETS_DIR", str(manifest.secrets_dir))
    monkeypatch.setenv("SECURE_COOKIES", "true" if secure_cookies else "false")
    base_url = "https://money.local" if secure_cookies else "http://testserver"
    return TestClient(create_app(), base_url=base_url)


def _login(client: TestClient, passphrase: str = DEV_SYNTHETIC_UI_PASSPHRASE) -> str:
    login_get = client.get("/login")
    assert login_get.status_code == 200
    csrf = _extract_csrf(login_get.text)
    resp = client.post(
        "/login",
        data={"passphrase": passphrase, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"
    return resp.headers.get("set-cookie", "")


def test_unauthenticated_redirects_and_htmx_401(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _make_client(monkeypatch, tmp_path)

    for path in ("/", "/ledger", "/mortgage", "/foreign-rental", "/aca-roth", "/simulations"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"
        assert "default-src 'self'" in r.headers["content-security-policy"]
        assert r.headers["x-frame-options"] == "DENY"
        assert r.headers["referrer-policy"] == "same-origin"

    # /favicon.ico returns 204 cleanly without bouncing to /login
    fav = client.get("/favicon.ico", follow_redirects=False)
    assert fav.status_code == 204

    # Exports are strictly protected too
    assert client.get("/export/workbook.xlsx", follow_redirects=False).status_code == 303
    assert client.get("/export/ledger.csv", follow_redirects=False).status_code == 303

    # HTMX requests get 401 + HX-Redirect
    htmx = client.get("/ledger", headers={"HX-Request": "true"}, follow_redirects=False)
    assert htmx.status_code == 401
    assert htmx.headers["hx-redirect"] == "/login"


def test_login_cookie_flags_secure_httponly_samesite_strict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _make_client(monkeypatch, tmp_path, secure_cookies=True)
    set_cookie = _login(client)
    lower = set_cookie.lower()
    assert "sm_session=" in lower
    assert "httponly" in lower
    assert "samesite=strict" in lower
    assert "secure" in lower


def test_login_rate_limiting_lockout_429(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _make_client(monkeypatch, tmp_path)
    login_page = client.get("/login")
    csrf = _extract_csrf(login_page.text)

    for _ in range(5):
        bad = client.post(
            "/login",
            data={"passphrase": "wrong-passphrase", "csrf_token": csrf},
            follow_redirects=False,
        )
        assert bad.status_code == 401

    locked = client.post(
        "/login",
        data={"passphrase": DEV_SYNTHETIC_UI_PASSPHRASE, "csrf_token": csrf},
        follow_redirects=False,
    )
    assert locked.status_code == 429
    assert "15 minutes" in locked.text


def test_csrf_and_origin_mismatch_block_unsafe_posts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _make_client(monkeypatch, tmp_path)

    # Missing CSRF token on /login => 403
    no_csrf = client.post(
        "/login",
        data={"passphrase": DEV_SYNTHETIC_UI_PASSPHRASE},
        follow_redirects=False,
    )
    assert no_csrf.status_code == 403

    _login(client)

    # Bad CSRF token on /scenarios/update => 403
    bad_csrf = client.post(
        "/scenarios/update",
        data={"csrf_token": "forged-token", "enhanced_8_5_cap": "true"},
        follow_redirects=False,
    )
    assert bad_csrf.status_code == 403

    # Mismatched Origin header => 403 even with valid CSRF token
    dash = client.get("/")
    csrf = _extract_csrf(dash.text)
    cross_origin = client.post(
        "/scenarios/update",
        data={"csrf_token": csrf, "enhanced_8_5_cap": "true"},
        headers={"Origin": "https://evil.example.com"},
        follow_redirects=False,
    )
    assert cross_origin.status_code == 403

    # Proxy-forwarded Host with :443 or X-Forwarded-Host matching Origin => allowed
    via_default_port = client.post(
        "/scenarios/update",
        data={"csrf_token": csrf, "enhanced_8_5_cap": "true"},
        headers={"Origin": "https://planner.example.local", "Host": "planner.example.local:443"},
        follow_redirects=False,
    )
    assert via_default_port.status_code == 303

    via_forwarded_host = client.post(
        "/scenarios/update",
        data={"csrf_token": csrf, "enhanced_8_5_cap": "true"},
        headers={
            "Origin": "https://money.example.local",
            "Host": "192.0.2.10:8091",
            "X-Forwarded-Host": "money.example.local",
        },
        follow_redirects=False,
    )
    assert via_forwarded_host.status_code == 303

    # Cross-origin still blocked when X-Forwarded-Host is set
    spoofed = client.post(
        "/scenarios/update",
        data={"csrf_token": csrf, "enhanced_8_5_cap": "true"},
        headers={
            "Origin": "https://evil.example.com",
            "Host": "192.0.2.10:8091",
            "X-Forwarded-Host": "money.example.local",
        },
        follow_redirects=False,
    )
    assert spoofed.status_code == 403

    # Explicit TRUSTED_ORIGINS allowlist works when proxy rewrites Host without X-Forwarded-Host
    monkeypatch.setenv("TRUSTED_ORIGINS", "https://money.example.local")
    via_allowlist = client.post(
        "/scenarios/update",
        data={"csrf_token": csrf, "enhanced_8_5_cap": "true"},
        headers={"Origin": "https://money.example.local", "Host": "192.0.2.10:8091"},
        follow_redirects=False,
    )
    assert via_allowlist.status_code == 303

    # Browser `Origin: null` allowed ONLY with unforgeable `Sec-Fetch-Site: same-origin`
    null_same_origin = client.post(
        "/scenarios/update",
        data={"csrf_token": csrf, "enhanced_8_5_cap": "true"},
        headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"},
        follow_redirects=False,
    )
    assert null_same_origin.status_code == 303

    null_cross_site = client.post(
        "/scenarios/update",
        data={"csrf_token": csrf, "enhanced_8_5_cap": "true"},
        headers={"Origin": "null", "Sec-Fetch-Site": "cross-site"},
        follow_redirects=False,
    )
    assert null_cross_site.status_code == 403

    null_no_fetch_site = client.post(
        "/scenarios/update",
        data={"csrf_token": csrf, "enhanced_8_5_cap": "true"},
        headers={"Origin": "null"},
        follow_redirects=False,
    )
    assert null_no_fetch_site.status_code == 403


def test_authenticated_views_scenario_toggle_and_1click_exports(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client = _make_client(monkeypatch, tmp_path)
    _login(client)

    # Verify all primary UI views render 200 with zero external CDN links
    for path, expected_heading in (
        ("/", "Plan Overview"),
        ("/ledger", "Deterministic Year-by-Year Audit Ledger"),
        ("/mortgage", "California Primary Residence"),
        ("/foreign-rental", "Out-of-Country Rental Property"),
        ("/aca-roth", "ACA Marketplace"),
        ("/simulations", "Shiller Historical Backtest"),
    ):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} failed"
        assert expected_heading in resp.text
        assert "cdn." not in resp.text.lower()
        assert "https://" not in resp.text  # Zero external CDN script/style URLs

    # Scenario update with valid CSRF + open-redirect protection
    ledger_page = client.get("/ledger")
    csrf = _extract_csrf(ledger_page.text)
    upd = client.post(
        "/scenarios/update",
        data={
            "csrf_token": csrf,
            "next_path": "https://evil.example.com/phish",
            "enhanced_8_5_cap": "true",
            "primary_payoff_year": "2034",
            "fx_volatility": "false",
        },
        follow_redirects=False,
    )
    assert upd.status_code == 303
    # Open redirect stripped to safe "/"
    assert upd.headers["location"] == "/"

    # 1-click multi-sheet .xlsx download
    xlsx = client.get("/export/workbook.xlsx")
    assert xlsx.status_code == 200
    assert "spreadsheetml" in xlsx.headers["content-type"]
    wb = openpyxl.load_workbook(io.BytesIO(xlsx.content))
    assert wb.sheetnames == [
        "Summary",
        "Annual Audit Ledger",
        "Fed vs CA Tax",
        "Foreign Rental & Sec 988",
        "Roth Ladder",
        "ACA & IRMAA",
        "Backtest & MC",
    ]

    # 1-click .csv download
    csv_resp = client.get("/export/ledger.csv")
    assert csv_resp.status_code == 200
    assert "Ending_Net_Worth_USD" in csv_resp.text

    # Logout invalidates session
    dash = client.get("/")
    logout_csrf = _extract_csrf(dash.text)
    out = client.post("/logout", data={"csrf_token": logout_csrf}, follow_redirects=False)
    assert out.status_code == 303
    assert out.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).status_code == 303

    # Fetch/JSON requests on expired sessions receive structured 401 JSON (not 303 HTML)
    fetch_resp = client.get(
        "/expenses/transactions",
        headers={"Accept": "application/json", "X-Requested-With": "fetch"},
        follow_redirects=False,
    )
    assert fetch_resp.status_code == 401
    assert fetch_resp.json()["ok"] is False
    assert fetch_resp.json()["login_url"] == "/login"


def test_rate_limiter_reset_only_reclaims_own_ip_global_slots() -> None:
    """A legitimate IP logging in must not clear another IP's global rate-limit failures."""
    limiter = LoginRateLimiter(max_failures=3, global_max_failures=4)
    assert limiter.reserve("attacker-1") is True
    assert limiter.reserve("attacker-2") is True
    assert limiter.reserve("attacker-3") is True
    assert limiter.reserve("legit-user") is True
    # Global cap (4) is now reached
    assert limiter.is_locked("attacker-4") is True
    # Legit user succeeds and resets ONLY its 1 slot (not attacker slots)
    limiter.reset("legit-user")
    assert limiter.reserve("attacker-4") is True
    # Now back at 4 global failures (attacker-1, 2, 3, 4) -> locked again
    assert limiter.reserve("attacker-5") is False
