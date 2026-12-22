"""Argon2id passphrase auth, IP login rate limiting, Docker secret loading, and auth middleware."""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import secrets
import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

PUBLIC_PATHS = frozenset(
    {"/login", "/login/setup", "/healthz", "/favicon.ico", "/api/auth/status", "/api/auth/setup"}
)
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
MIN_SESSION_SECRET_LEN = 32

_hasher = PasswordHasher()
# Precomputed Argon2id hash (m=65536, t=3, p=4) verified when passphrase hash is missing so
# timing does not leak secret state and module import never stalls on Argon2id key derivation.
DUMMY_HASH = (
    "$argon2id$v=19$m=65536,t=3,p=4$eKPkBkvlJuFbHLgLinZXBw"
    "$qlnX28zAdhgh4WYvY7JfcLlQQCUHX1myDpO2gr+O2Y0"
)


def hash_passphrase(passphrase: str) -> str:
    return _hasher.hash(passphrase)


def verify_passphrase(passphrase_hash: str | None, passphrase: str) -> bool:
    """Timing-safe Argon2id verification against a stored hash (or DUMMY_HASH if missing)."""
    target = passphrase_hash if passphrase_hash else DUMMY_HASH
    try:
        matched = _hasher.verify(target, passphrase)
    except (VerificationError, InvalidHashError):
        return False
    return bool(passphrase_hash) and matched


def load_secret(secrets_dir: Path, name: str) -> str | None:
    """Read a secret from `<secrets_dir>/<name>` or `<secrets_dir>/<name>.txt`."""
    for candidate in (secrets_dir / name, secrets_dir / f"{name}.txt"):
        if candidate.is_file():
            value = candidate.read_text(encoding="utf-8").strip()
            if value:
                return value
    return None


def load_session_secret(secrets_dir: Path) -> str:
    """Load session signing secret from Docker secrets, or return an ephemeral CSPRNG key.

    The ephemeral fallback keeps unmounted CI `/healthz` smoke tests working cleanly without
    ever using a hardcoded fallback key.
    """
    existing = load_secret(secrets_dir, "session_secret")
    if existing and len(existing) >= MIN_SESSION_SECRET_LEN:
        return existing
    if existing:
        logger.warning(
            "Configured session_secret is shorter than %d characters; falling back to an "
            "ephemeral key (sessions will reset on restart).",
            MIN_SESSION_SECRET_LEN,
        )
    return secrets.token_hex(32)


def secure_cookies_enabled() -> bool:
    """Default True (production HTTPS); set `SECURE_COOKIES=false` only for local HTTP dev."""
    raw = os.environ.get("SECURE_COOKIES", "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"(?i)(passphrase|password|secret|token|csrf_token)\s*[=:]\s*[^\s&;\"']+"),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"\$argon2[a-z0-9$=+/_-]+"), "[REDACTED_HASH]"),
    (re.compile(r"(?i)(sm_session|session_secret)=[^;\s]+"), r"\1=[REDACTED]"),
)


class SecretScrubbingFilter(logging.Filter):
    """Logging filter that scrubs passphrases, Argon2 hashes, and session secrets from log lines."""

    @staticmethod
    def scrub_text(text: str) -> str:
        out = text
        for pattern, repl in _SCRUB_PATTERNS:
            out = pattern.sub(repl, out)
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        record.msg = self.scrub_text(rendered)
        record.args = None
        return True


class LoginRateLimiter:
    """Thread-safe bounded in-memory login failure limiter with per-IP and global caps."""

    def __init__(
        self,
        max_failures: int = 5,
        window: timedelta = timedelta(minutes=15),
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        max_tracked_keys: int = 4096,
        global_max_failures: int = 100,
    ) -> None:
        self._max = max_failures
        self._window = window
        self._clock = clock
        self._max_keys = max(16, max_tracked_keys)
        self._global_max = max(max_failures, global_max_failures)
        self._failures: dict[str, list[datetime]] = {}
        self._global_failures: list[tuple[datetime, str]] = []
        self._lock = threading.Lock()

    def _sweep_expired(self, cutoff: datetime) -> None:
        self._global_failures = [(t, k) for t, k in self._global_failures if t > cutoff]
        expired_keys = [k for k, ts in self._failures.items() if not any(t > cutoff for t in ts)]
        for k in expired_keys:
            self._failures.pop(k, None)
        # Enforce hard key cap to prevent unbounded memory growth under spoofed IPs
        while len(self._failures) >= self._max_keys:
            oldest_key = min(self._failures, key=lambda k: self._failures[k][-1])
            self._failures.pop(oldest_key, None)

    def _recent(self, key: str) -> list[datetime]:
        cutoff = self._clock() - self._window
        recent = [t for t in self._failures.get(key, []) if t > cutoff]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return recent

    def is_locked(self, key: str) -> bool:
        with self._lock:
            cutoff = self._clock() - self._window
            self._global_failures = [(t, k) for t, k in self._global_failures if t > cutoff]
            if len(self._global_failures) >= self._global_max:
                return True
            return len(self._recent(key)) >= self._max

    def reserve(self, key: str) -> bool:
        """Atomically claim an attempt slot; returns False if locked. Call reset() on success."""
        with self._lock:
            now = self._clock()
            cutoff = now - self._window
            if (
                len(self._failures) >= self._max_keys // 2
                or len(self._global_failures) >= self._global_max
            ):
                self._sweep_expired(cutoff)
            else:
                self._global_failures = [(t, k) for t, k in self._global_failures if t > cutoff]
            if len(self._global_failures) >= self._global_max:
                return False
            recent = self._recent(key)
            if len(recent) >= self._max:
                return False
            recent.append(now)
            if key not in self._failures and len(self._failures) >= self._max_keys:
                self._failures.pop(next(iter(self._failures)), None)
            self._failures[key] = recent
            self._global_failures.append((now, key))
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            if self._global_failures:
                # Reclaim only this IP's failure slots from the global counter on successful login
                self._global_failures = [(t, k) for t, k in self._global_failures if k != key]


logger = logging.getLogger("uvicorn.error")


def _normalize_host(netloc: str, scheme: str = "") -> str:
    """Lowercase host[:port] and strip default :80/:443 ports for proxy-safe comparison."""
    value = netloc.strip().lower()
    if (scheme == "https" or not scheme) and value.endswith(":443"):
        return value[:-4]
    if (scheme == "http" or not scheme) and value.endswith(":80"):
        return value[:-3]
    return value


def _trusted_origin_hosts() -> frozenset[str]:
    """Parse optional comma-separated `TRUSTED_ORIGINS` values into normalized hosts."""
    raw = os.environ.get("TRUSTED_ORIGINS", "")
    hosts: set[str] = set()
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        parsed = urlsplit(item if "://" in item else f"https://{item}")
        normalized = _normalize_host(parsed.netloc, parsed.scheme.lower())
        if normalized:
            hosts.add(normalized)
    return frozenset(hosts)


def _is_trusted_proxy_peer(client_host: str | None) -> bool:
    """Return True only if `client_host` is explicitly listed in `FORWARDED_ALLOW_IPS`."""
    if not client_host:
        return False
    raw = os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1")
    entries = [e.strip() for e in raw.split(",") if e.strip()]
    if "*" in entries:
        return True
    effective_host = "127.0.0.1" if client_host in {"testclient", "localhost"} else client_host
    try:
        peer_ip = ipaddress.ip_address(effective_host)
    except ValueError:
        return effective_host in entries
    for entry in entries:
        try:
            if "/" in entry:
                if peer_ip in ipaddress.ip_network(entry, strict=False):
                    return True
            elif peer_ip == ipaddress.ip_address(entry):
                return True
        except ValueError:
            continue
    return False


def _origin_mismatch(request: Request) -> bool:
    """Defense in depth beside CSRF tokens & SameSite=Strict: present Origin must match Host.

    Behind reverse proxies (e.g. Nginx Proxy Manager), `X-Forwarded-Host` is honored ONLY when
    the direct TCP peer matches `FORWARDED_ALLOW_IPS`, or when the host is explicitly allowlisted
    via `TRUSTED_ORIGINS`.
    """
    origin = request.headers.get("origin")
    if origin is None:
        return False
    # Some browsers / privacy settings send `Origin: null` on same-origin form POSTs when
    # strict referrer policies are active; trust `Sec-Fetch-Site: same-origin` (unforgeable by JS).
    if origin.strip().lower() == "null":
        sec_fetch_site = request.headers.get("sec-fetch-site", "").strip().lower()
        if sec_fetch_site == "same-origin":
            return False
        logger.warning(
            "Cross-origin request blocked: method=%s path=%s origin='null' sec_fetch_site=%r",
            request.method,
            request.url.path,
            sec_fetch_site,
        )
        return True
    parsed = urlsplit(origin)
    origin_host = _normalize_host(parsed.netloc, parsed.scheme.lower())
    if not origin_host:
        return True

    if origin_host in _trusted_origin_hosts():
        return False

    peer_host = request.client.host if request.client else None
    forwarded_host = (
        request.headers.get("x-forwarded-host", "").split(",")[0].strip()
        if _is_trusted_proxy_peer(peer_host)
        else ""
    )
    expected_host = _normalize_host(forwarded_host or request.headers.get("host", ""))
    if origin_host != expected_host:
        logger.warning(
            "Cross-origin request blocked: method=%s path=%s origin=%r host=%r x_forwarded_host=%r",
            request.method,
            request.url.path,
            origin,
            request.headers.get("host", ""),
            forwarded_host,
        )
        return True
    return False


DEMO_READONLY_ALLOWED_POST_PATHS: frozenset[str] = frozenset(
    {"/scenarios/update", "/scenarios/reset"}
)


def demo_readonly_enabled() -> bool:
    """Return True when running as a public read-only live demo (`DEMO_READONLY=true`)."""
    return os.environ.get("DEMO_READONLY", "").strip().lower() in {"1", "true", "yes"}


class AuthMiddleware(BaseHTTPMiddleware):
    """Require an authenticated session on all non-public routes and enforce Origin checks."""

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        if request.method in UNSAFE_METHODS and _origin_mismatch(request):
            return Response("Cross-origin request blocked", status_code=403)
        path = request.url.path
        if demo_readonly_enabled():
            request.session["authenticated"] = True
            if request.method in UNSAFE_METHODS and path not in DEMO_READONLY_ALLOWED_POST_PATHS:
                accept = request.headers.get("accept", "").lower()
                requested_with = request.headers.get("x-requested-with", "").lower()
                if (
                    path.startswith("/api/")
                    or "application/json" in accept
                    or requested_with == "fetch"
                ):
                    return JSONResponse(
                        {
                            "ok": False,
                            "error": (
                                "Read-only live demo — self-host with Docker to save your own data."
                            ),
                        },
                        status_code=403,
                    )
                request.session["flash_err"] = (
                    "Read-only live demo — interactive what-if scenarios work, "
                    "but saving changes is disabled. Self-host with Docker to add your own data."
                )
                return RedirectResponse("/", status_code=303)
            return await call_next(request)
        if path in PUBLIC_PATHS or path.startswith("/static/"):
            return await call_next(request)
        if not request.session.get("authenticated"):
            if request.headers.get("HX-Request"):
                return Response(status_code=401, headers={"HX-Redirect": "/login"})
            accept = request.headers.get("accept", "").lower()
            requested_with = request.headers.get("x-requested-with", "").lower()
            if "application/json" in accept or requested_with == "fetch":
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "Session expired. Please sign in again.",
                        "login_url": "/login",
                    },
                    status_code=401,
                )
            return RedirectResponse("/login", status_code=303)
        return await call_next(request)
