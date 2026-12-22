"""Shared UI/auth test helpers backed exclusively by synthetic data in tmp_path."""

from __future__ import annotations

import functools
import re
from pathlib import Path
from typing import Any

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from centsibility.main import create_app


@functools.lru_cache(maxsize=8)
def cached_passphrase_hash(passphrase: str) -> str:
    """Hash a synthetic test passphrase once per process to avoid repeated Argon2id cost."""
    return PasswordHasher().hash(passphrase)


def extract_csrf(html: str) -> str:
    """Extract the hidden ``csrf_token`` value from a rendered HTML response."""
    match = re.search(r'name="csrf_token"\s+value="([^"]+)"', html)
    assert match is not None, "csrf_token hidden input not found"
    return match.group(1)


def make_authenticated_client(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    passphrase: str = "synthetic-test-passphrase-2026",
    session_secret: str = "c" * 64,
    csrf_path: str = "/expenses/import",
    price_provider: Any = None,
) -> tuple[TestClient, Path, str]:
    """Create an isolated app + TestClient in ``tmp_path`` and return (client, db, csrf)."""
    secrets_dir = tmp_path / "secrets"
    secrets_dir.mkdir(exist_ok=True)
    (secrets_dir / "ui_passphrase_hash").write_text(
        cached_passphrase_hash(passphrase) + "\n", encoding="utf-8"
    )
    (secrets_dir / "session_secret").write_text(session_secret + "\n", encoding="utf-8")
    db_path = tmp_path / "app" / "centsibility.db"

    monkeypatch.setenv("CENTSIBILITY_DB_PATH", str(db_path))
    monkeypatch.setenv("SECRETS_DIR", str(secrets_dir))
    monkeypatch.setenv("SECURE_COOKIES", "false")

    app = create_app()
    if price_provider is not None:
        app.state.price_provider = price_provider
    client = TestClient(app)

    login_get = client.get("/login")
    login_csrf = extract_csrf(login_get.text)
    resp = client.post(
        "/login",
        data={"passphrase": passphrase, "csrf_token": login_csrf},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    page = client.get(csrf_path)
    assert page.status_code == 200
    return client, db_path, extract_csrf(page.text)
