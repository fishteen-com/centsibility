"""Gate 3 End-to-End Docker Stack Test Suite (macOS local Docker before mini-PC deploy).

Deselected by default (`addopts = "-m 'not docker and not network'"`).
Run after starting the synthetic local dev stack:
    uv run python scripts/generate_fixtures.py --output ./dev_data --with-docker-secrets
    docker compose -f docker-compose.yml -f docker-compose.dev.yml up -d --build --wait
    uv run pytest -m docker -v
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

import httpx
import pytest

from scripts.generate_fixtures import DEV_SYNTHETIC_UI_PASSPHRASE

CENTSIBILITY_URL = "http://127.0.0.1:8000"


def _docker_inspect(container: str) -> dict[str, Any]:
    proc = subprocess.run(
        ["docker", "inspect", container],
        check=True,
        capture_output=True,
        text=True,
    )
    items: list[dict[str, Any]] = json.loads(proc.stdout)
    assert len(items) == 1
    return items[0]


@pytest.mark.docker
def test_docker_containers_hardening_and_localhost_bindings() -> None:
    info = _docker_inspect("centsibility")
    config = info["Config"]
    host_cfg = info["HostConfig"]
    state = info["State"]

    assert config["User"] == "10001:10001"
    assert host_cfg["ReadonlyRootfs"] is True
    assert "ALL" in (host_cfg["CapDrop"] or [])
    assert "no-new-privileges:true" in (host_cfg["SecurityOpt"] or [])
    assert state["Health"]["Status"] == "healthy"

    bindings = host_cfg["PortBindings"]["8000/tcp"]
    assert all(b["HostIp"] == "127.0.0.1" for b in bindings)


@pytest.mark.docker
def test_docker_e2e_auth_healthz_sqlite_dashboard_and_headers() -> None:
    with httpx.Client(base_url=CENTSIBILITY_URL, follow_redirects=False, timeout=30.0) as client:
        # 1. Public /healthz reports healthy + SQLite DB ready + secrets ready
        health = client.get("/healthz")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["db_ready"] is True
        assert body["secrets_ready"] is True
        assert "setup_ready" in body

        # 2. Unauthenticated / redirects to /login
        unauth = client.get("/")
        assert unauth.status_code == 303
        assert unauth.headers["location"] == "/login"

        # 3. Fetch /login CSRF token and authenticate with synthetic passphrase
        login_page = client.get("/login")
        assert login_page.status_code == 200
        match = re.search(r'name="csrf_token"\s+value="([^"]+)"', login_page.text)
        assert match is not None
        csrf = match.group(1)

        login_resp = client.post(
            "/login",
            data={"passphrase": DEV_SYNTHETIC_UI_PASSPHRASE, "csrf_token": csrf},
        )
        assert login_resp.status_code == 303
        assert login_resp.headers["location"] == "/"

        # 4. Authenticated Dashboard renders SQLite-backed UI cleanly with strict CSP
        dash = client.get("/")
        assert dash.status_code == 200
        assert "Retirement Planning Dashboard" in dash.text
        assert "style=" not in dash.text
        assert "default-src 'self'" in dash.headers.get("content-security-policy", "")
        assert dash.headers.get("x-frame-options") == "DENY"
        assert dash.headers.get("x-content-type-options") == "nosniff"
        assert dash.headers.get("referrer-policy") == "same-origin"

        # 5. Methodology and setup pages load cleanly
        meth = client.get("/methodology")
        assert meth.status_code == 200
        assert "Tax &amp; Planning Methodology" in meth.text
        assert "Documentation file not found" not in meth.text
        assert "style=" not in meth.text
