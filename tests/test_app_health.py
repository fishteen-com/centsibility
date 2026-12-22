"""Tests for FastAPI entrypoint readiness, security headers, and secret initialization."""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from centsibility.main import create_app
from scripts.init_secrets import init_secrets_dir


def test_healthz_and_security_headers_on_fresh_empty_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(tmp_path / "app" / "centsibility.db"))
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path / "missing_secrets"))
    monkeypatch.setenv("SECURE_COOKIES", "false")

    client = TestClient(create_app())
    resp = client.get("/healthz")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["status"] == "ok"
    assert payload["db_ready"] is True
    assert payload["setup_ready"] is False
    assert payload["setup_completed_steps"] == 1  # optional lots when no taxable accounts exist
    assert payload["secrets_ready"] is False
    # session_secret is auto-persisted in SQLite; ui_passphrase_hash not yet configured
    assert payload["secrets_count"] == 1
    assert payload["secrets_expected"] == 2

    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in resp.headers["content-security-policy"]


def test_healthz_and_empty_dashboard_never_leak_secrets_or_fake_numbers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    secrets_dir = tmp_path / "run_secrets"
    secrets_dir.mkdir()
    ui_passphrase = "super-secret-value-never-expose"
    (secrets_dir / "ui_passphrase_hash").write_text(
        PasswordHasher().hash(ui_passphrase) + "\n", encoding="utf-8"
    )
    (secrets_dir / "session_secret").write_text("a" * 64 + "\n", encoding="utf-8")

    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(tmp_path / "app" / "centsibility.db"))
    monkeypatch.setenv("SECRETS_DIR", str(secrets_dir))
    monkeypatch.setenv("SECURE_COOKIES", "false")

    client = TestClient(create_app())
    health = client.get("/healthz")
    assert health.status_code == 200
    body = health.json()
    assert body["db_ready"] is True
    assert body["setup_ready"] is False
    assert body["secrets_ready"] is True
    assert body["secrets_count"] == 2
    assert ui_passphrase not in health.text

    # Unauthenticated / must redirect to /login
    unauth = client.get("/", follow_redirects=False)
    assert unauth.status_code == 303
    assert unauth.headers["location"] == "/login"

    # Log in via CSRF-protected /login and confirm empty DB shows Setup Checklist (zero fake data)
    login_page = client.get("/login")
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.text)
    assert m is not None
    login_resp = client.post(
        "/login",
        data={"passphrase": ui_passphrase, "csrf_token": m.group(1)},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303

    home = client.get("/")
    assert home.status_code == 200
    assert "Database: Ready" in home.text
    assert "2 / 2 ready" in home.text
    assert "Complete Your Plan Setup" in home.text
    assert "Setup Required" in home.text
    assert ui_passphrase not in home.text
    # Ensure zero hardcoded fallback numbers leak onto an empty dashboard
    for forbidden in ("$220,000", "$820,000", "$1,350,000", "$32,000"):
        assert forbidden not in home.text

    # Secondary tabs render cleanly without 500 errors on an empty DB
    for path in ("/ledger", "/mortgage", "/foreign-rental", "/aca-roth", "/simulations"):
        tab = client.get(path)
        assert tab.status_code == 200


def test_init_secrets_dir_writes_mode_600_and_argon2_hash(tmp_path: Path) -> None:
    secrets_dir = tmp_path / "secrets"
    statuses = init_secrets_dir(
        secrets_dir,
        ui_passphrase="correct-horse-battery-staple",
    )
    assert set(statuses.keys()) == {"ui_passphrase_hash.txt", "session_secret.txt"}
    assert all(v == "written" for v in statuses.values())

    dir_mode = stat.S_IMODE(os.stat(secrets_dir).st_mode)
    assert dir_mode == 0o700

    for name in statuses:
        file_mode = stat.S_IMODE(os.stat(secrets_dir / name).st_mode)
        assert file_mode == 0o600

    ui_hash = (secrets_dir / "ui_passphrase_hash.txt").read_text(encoding="utf-8").strip()
    assert PasswordHasher().verify(ui_hash, "correct-horse-battery-staple")

    session_key = (secrets_dir / "session_secret.txt").read_text(encoding="utf-8").strip()
    assert len(session_key) == 64

    # Second call without force keeps existing secrets untouched
    second = init_secrets_dir(
        secrets_dir,
        ui_passphrase="another-very-long-passphrase",
        force=False,
    )
    assert all(v == "kept_existing" for v in second.values())
    assert (secrets_dir / "session_secret.txt").read_text(encoding="utf-8").strip() == session_key


def test_first_run_db_secrets_ready_and_demo_banner_clear_workflow(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(tmp_path / "app" / "centsibility.db"))
    monkeypatch.setenv("SECRETS_DIR", str(tmp_path / "missing_secrets"))
    monkeypatch.setenv("SECURE_COOKIES", "false")

    client = TestClient(create_app())

    # Complete first-run passphrase setup (no mounted secret files)
    login_page = client.get("/login")
    m = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.text)
    assert m is not None
    setup_resp = client.post(
        "/login/setup",
        data={
            "passphrase": "my-fresh-onboarding-passphrase",
            "confirm_passphrase": "my-fresh-onboarding-passphrase",
            "csrf_token": m.group(1),
        },
        follow_redirects=False,
    )
    assert setup_resp.status_code == 303

    # Healthz must now report both secrets ready (DB-backed)
    health = client.get("/healthz").json()
    assert health["db_ready"] is True
    assert health["secrets_ready"] is True
    assert health["secrets_count"] == 2

    # Fresh dashboard shows setup checklist, no demo banner, no false-positive warning
    home = client.get("/")
    assert home.status_code == 200
    assert "Complete Your Plan Setup" in home.text
    assert "Sample Test Data:" not in home.text
    assert "System check:" not in home.text

    # Load synthetic sample household via /demo/load
    m_demo = re.search(r'action="/demo/load"[\s\S]*?name="csrf_token"\s+value="([^"]+)"', home.text)
    assert m_demo is not None
    load_resp = client.post(
        "/demo/load",
        data={"csrf_token": m_demo.group(1)},
        follow_redirects=True,
    )
    assert load_resp.status_code == 200
    assert "Sample Test Data:" in load_resp.text
    assert "Clear &amp; Add My Own Data" in load_resp.text
    assert "System check:" not in load_resp.text

    # Banner also appears on secondary pages while in demo mode
    profile_page = client.get("/setup/profile")
    assert profile_page.status_code == 200
    assert "Sample Test Data:" in profile_page.text

    # Clear sample data via /demo/clear -> returns to clean setup checklist, keeps auth
    m_clear = re.search(
        r'action="/demo/clear"[\s\S]*?name="csrf_token"\s+value="([^"]+)"', load_resp.text
    )
    assert m_clear is not None
    clear_resp = client.post(
        "/demo/clear",
        data={"csrf_token": m_clear.group(1)},
        follow_redirects=True,
    )
    assert clear_resp.status_code == 200
    assert "Complete Your Plan Setup" in clear_resp.text
    assert "Sample Test Data:" not in clear_resp.text
    assert "Sample test data cleared." in clear_resp.text

    # Verify auth secrets are still intact in SQLite
    health_after = client.get("/healthz").json()
    assert health_after["secrets_ready"] is True
    assert health_after["setup_ready"] is False
