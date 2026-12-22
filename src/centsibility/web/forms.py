"""Shared form parsing, flash-message, upload, validation, and download helpers for web routes."""

from __future__ import annotations

import re
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from fastapi import Request, Response
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from centsibility.money import HUNDRED, parse_number

MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB limit for CSV & JSON uploads
_SLUG_RE = re.compile(r"[^a-z0-9]+")

MEDIA_TYPE_CSV = "text/csv; charset=utf-8"
MEDIA_TYPE_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
MEDIA_TYPE_JSON = "application/json; charset=utf-8"


async def read_bounded_upload(upload: UploadFile, *, label: str) -> bytes:
    """Read an uploaded file enforcing MAX_UPLOAD_BYTES so huge bodies cannot OOM the worker."""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await upload.read(65536)
        if not chunk:
            break
        total += len(chunk)
        if total > MAX_UPLOAD_BYTES:
            raise ValueError(
                f"{label} exceeds the {MAX_UPLOAD_BYTES // (1024 * 1024)} MB upload limit."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def slugify(text: str, prefix: str = "item") -> str:
    """Normalize arbitrary UI text into a compact snake_case identifier."""
    slug = _SLUG_RE.sub("_", text.strip().lower()).strip("_")
    return slug or f"{prefix}_{uuid.uuid4().hex[:6]}"


def pop_flashes(request: Request) -> tuple[str | None, str | None]:
    """Pop one-shot flash banners from the signed session."""
    ok = request.session.pop("flash_ok", None)
    err = request.session.pop("flash_err", None)
    return (ok if isinstance(ok, str) else None, err if isinstance(err, str) else None)


def resolve_flashes(
    request: Request,
    explicit_ok: str | None = None,
    explicit_err: str | None = None,
) -> tuple[str | None, str | None]:
    """Return explicit inline flash banners when supplied, otherwise pop from session."""
    if explicit_ok is not None or explicit_err is not None:
        return (explicit_ok, explicit_err)
    return pop_flashes(request)


def set_flash(request: Request, *, ok: str | None = None, err: str | None = None) -> None:
    """Store one-shot flash banner text in the signed session."""
    if ok is not None:
        request.session["flash_ok"] = ok
    if err is not None:
        request.session["flash_err"] = err


def fstr(form: Any, key: str, default: str = "") -> str:
    val = form.get(key)
    return str(val).strip() if val is not None else default


def fbool(form: Any, key: str) -> bool:
    return fstr(form, key).lower() in {"1", "true", "on", "yes"}


def parse_dec(raw: str, label: str, *, default: Decimal | None = None) -> Decimal:
    cleaned = raw.strip()
    if not cleaned:
        if default is not None:
            return default
        raise ValueError(f"{label} is required")
    try:
        val = parse_number(cleaned)
    except ValueError as exc:
        raise ValueError(f"{label}: invalid number {raw!r}") from exc
    if not val.is_finite():
        raise ValueError(f"{label}: must be a finite number")
    return val


def parse_pct(raw: str, label: str, *, default: Decimal | None = None) -> Decimal:
    """Convert human percentage input (e.g. '3.125' or '60') to exact Decimal fraction."""
    cleaned = raw.strip().rstrip("%").strip()
    if not cleaned:
        if default is not None:
            return default
        raise ValueError(f"{label} is required")
    try:
        pct = Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError(f"{label}: invalid percentage {raw!r}") from exc
    if not pct.is_finite():
        raise ValueError(f"{label}: must be finite")
    return pct / HUNDRED


def parse_int(raw: str, label: str, *, default: int | None = None) -> int:
    cleaned = raw.strip()
    if not cleaned:
        if default is not None:
            return default
        raise ValueError(f"{label} is required")
    try:
        return int(cleaned)
    except ValueError as exc:
        raise ValueError(f"{label}: expected integer, got {raw!r}") from exc


def parse_date(raw: str, label: str, *, allow_blank: bool = False) -> date | None:
    cleaned = raw.strip()
    if not cleaned:
        if allow_blank:
            return None
        raise ValueError(f"{label} is required (YYYY-MM-DD)")
    try:
        return date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"{label}: invalid date {raw!r} (expected YYYY-MM-DD)") from exc


def format_validation_error(exc: Exception) -> str:
    """Render Pydantic `ValidationError` or plain `ValueError` into a compact user banner."""
    if isinstance(exc, ValidationError):
        parts = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ()))
            msg = err.get("msg", "invalid value")
            parts.append(f"{loc}: {msg}" if loc else msg)
        return "; ".join(parts) or str(exc)
    return str(exc)


def wants_json_response(request: Request) -> bool:
    """True when the request came from `fetch()` expecting JSON instead of a 303 redirect."""
    accept = request.headers.get("accept", "").lower()
    requested_with = request.headers.get("x-requested-with", "").lower()
    return "application/json" in accept or requested_with == "fetch"


def download_response(data: bytes, filename: str, *, media_type: str) -> Response:
    """Return a binary attachment response with a standard `Content-Disposition` header."""
    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
