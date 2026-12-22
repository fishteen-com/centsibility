"""Synchronizer CSRF token helpers bound to the signed HttpOnly session cookie."""

from __future__ import annotations

import hmac
import secrets

from fastapi import HTTPException, Request

CSRF_SESSION_KEY = "csrf_token"
CSRF_HEADER_NAME = "x-csrf-token"


def get_or_create_csrf_token(request: Request) -> str:
    """Return the current session's CSRF token, minting a fresh CSPRNG token if absent."""
    token = request.session.get(CSRF_SESSION_KEY)
    if isinstance(token, str) and len(token) >= 32:
        return token
    fresh = secrets.token_urlsafe(32)
    request.session[CSRF_SESSION_KEY] = fresh
    return fresh


def rotate_csrf_token(request: Request) -> str:
    """Rotate CSRF token (called on login to prevent session fixation)."""
    fresh = secrets.token_urlsafe(32)
    request.session[CSRF_SESSION_KEY] = fresh
    return fresh


def validate_csrf_token(request: Request, submitted_token: str | None = None) -> bool:
    """Verify submitted form or `X-CSRF-Token` header against the session CSRF token."""
    expected = request.session.get(CSRF_SESSION_KEY)
    if not isinstance(expected, str) or not expected:
        return False
    candidate = submitted_token or request.headers.get(CSRF_HEADER_NAME)
    if not isinstance(candidate, str) or not candidate:
        return False
    return hmac.compare_digest(expected, candidate)


def require_csrf(request: Request, submitted_token: str | None = None) -> None:
    """Raise HTTP 403 if the request lacks a valid session-bound CSRF token."""
    if not validate_csrf_token(request, submitted_token):
        raise HTTPException(status_code=403, detail="Invalid or missing CSRF token")
