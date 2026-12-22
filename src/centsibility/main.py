"""FastAPI entrypoint for the self-hosted Centsibility web application.

Security baseline:
- Argon2id passphrase auth with timing-safe DUMMY_HASH & IP lockout (`LoginRateLimiter`)
- Signed `HttpOnly`, `SameSite=Strict`, `Secure` (behind HTTPS) session cookies
- Synchronizer CSRF tokens + `Origin`/`Host` defense-in-depth on all unsafe methods
- Strict CSP (`default-src 'self'`, zero CDNs) & security headers on every response
- Public `/healthz` readiness probe (works cleanly unmounted during CI smoke tests)
"""

from __future__ import annotations

import logging
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from centsibility import __version__
from centsibility.demo import seed_synthetic_demo_store
from centsibility.security.auth import (
    AuthMiddleware,
    LoginRateLimiter,
    SecretScrubbingFilter,
    demo_readonly_enabled,
    load_secret,
    load_session_secret,
    secure_cookies_enabled,
)
from centsibility.storage.db import CentsibilityStore
from centsibility.web.api_routes import api_router
from centsibility.web.expense_routes import expense_router
from centsibility.web.portfolio import portfolio_router
from centsibility.web.routes import router as web_router
from centsibility.web.setup_routes import setup_router

STATIC_DIR = Path(__file__).resolve().parent / "web" / "static"
SESSION_MAX_AGE_SECONDS = 7 * 24 * 60 * 60

EXPECTED_SECRET_NAMES: tuple[str, ...] = (
    "ui_passphrase_hash",
    "session_secret",
)

STRICT_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


def _inspect_runtime_readiness() -> dict[str, Any]:
    """Return non-sensitive boolean readiness indicators (never secret or financial values)."""
    secrets_dir = Path(os.environ.get("SECRETS_DIR", "/run/secrets"))
    store = CentsibilityStore()

    db_ready = store.is_writable()
    setup_ready = False
    setup_completed = 0
    if db_ready:
        try:
            progress = store.get_setup_progress()
            setup_ready = progress.is_ready_to_simulate
            setup_completed = progress.total_completed_count
        except Exception:
            setup_ready = False
            setup_completed = 0

    expected_names = (
        ("session_secret",) if demo_readonly_enabled() else EXPECTED_SECRET_NAMES
    )
    secrets_present = {
        name: (
            load_secret(secrets_dir, name) is not None
            or (db_ready and store.get_auth_value(name) is not None)
        )
        for name in expected_names
    }

    return {
        "status": "ok",
        "version": __version__,
        "db_ready": db_ready,
        "setup_ready": setup_ready,
        "setup_completed_steps": setup_completed,
        "setup_total_steps": 4,
        "secrets_ready": all(secrets_present.values()),
        "secrets_count": sum(1 for present in secrets_present.values() if present),
        "secrets_expected": len(expected_names),
    }


def create_app() -> FastAPI:
    """Create and configure the hardened Centsibility FastAPI application."""
    secrets_dir = Path(os.environ.get("SECRETS_DIR", "/run/secrets"))

    app = FastAPI(
        title="Centsibility",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    scrub_filter = SecretScrubbingFilter()
    for log_name in ("", "uvicorn", "uvicorn.error", "uvicorn.access", "centsibility"):
        lg = logging.getLogger(log_name)
        if not any(isinstance(f, SecretScrubbingFilter) for f in lg.filters):
            lg.addFilter(scrub_filter)

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> Response:
        logging.getLogger("centsibility").exception(
            "Unhandled application error on %s %s", request.method, request.url.path
        )
        return HTMLResponse(
            content=(
                "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
                "<title>Error — Centsibility</title></head><body>"
                "<h1>Something went wrong</h1>"
                "<p>An unexpected error occurred while processing your request. "
                "<a href='/'>Return to Dashboard</a>.</p></body></html>"
            ),
            status_code=500,
        )
    app.state.rate_limiter = LoginRateLimiter()
    app.state.inspect_readiness = _inspect_runtime_readiness

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/healthz", response_class=JSONResponse)
    def healthz() -> dict[str, Any]:
        return _inspect_runtime_readiness()

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        return Response(status_code=204)

    app.include_router(web_router)
    app.include_router(portfolio_router)
    app.include_router(setup_router)
    app.include_router(expense_router)
    app.include_router(api_router)

    if demo_readonly_enabled():
        try:
            _demo_store = CentsibilityStore()
            if _demo_store.is_writable() and not _demo_store.is_demo_mode():
                seed_synthetic_demo_store(_demo_store)
        except Exception:
            logging.getLogger("centsibility").exception(
                "Failed to auto-seed read-only demo household"
            )

    session_key = load_secret(secrets_dir, "session_secret")
    if not session_key or len(session_key) < 32:
        try:
            _store = CentsibilityStore()
            if _store.is_writable():
                persisted = _store.get_auth_value("session_secret")
                if persisted and len(persisted) >= 32:
                    session_key = persisted
                else:
                    session_key = load_session_secret(secrets_dir)
                    _store.set_auth_value("session_secret", session_key)
            else:
                session_key = load_session_secret(secrets_dir)
        except Exception:
            session_key = load_session_secret(secrets_dir)

    # Starlette executes last-added middleware outermost:
    # SecurityHeaders -> SessionMiddleware -> AuthMiddleware -> Routes
    app.add_middleware(AuthMiddleware)
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_key,
        session_cookie="sm_session",
        max_age=SESSION_MAX_AGE_SECONDS,
        same_site="strict",
        https_only=secure_cookies_enabled(),
    )

    @app.middleware("http")
    async def add_security_headers(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy", STRICT_CSP)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        # `same-origin` leaks zero referrer externally while keeping browser `Origin` intact on POST
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Permissions-Policy",
            "camera=(), microphone=(), geolocation=()",
        )
        return response

    return app


app = create_app()
