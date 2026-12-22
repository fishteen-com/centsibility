"""Shared CSV header normalization, decoding, date, and number parsing utilities."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from centsibility.money import parse_number

COMMON_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%m/%d/%y",
    "%m-%d-%Y",
    "%Y/%m/%d",
    "%b %d, %Y",
    "%b-%d-%Y",
)

_BLANK_NUMERIC_SENTINELS = frozenset({"", "--", "-", "n/a", "N/A"})


def strip_bom(text: str) -> str:
    """Strip a leading UTF-8 BOM if present."""
    return text.lstrip("\ufeff")


def normalize_header(name: str) -> str:
    """Collapse whitespace, strip BOM, and lowercase a CSV header cell."""
    return " ".join(strip_bom(name).strip().lower().split())


def clean_cell(value: str | None) -> str:
    """Collapse internal whitespace and strip a CSV cell value."""
    return " ".join((value or "").strip().split())


def parse_date_any(raw: str, *, formats: tuple[str, ...] = COMMON_DATE_FORMATS) -> date | None:
    """Parse a date string across common US/ISO brokerage and bank CSV formats."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    for fmt in formats:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def try_parse_decimal(raw: str | None) -> Decimal | None:
    """Parse a CSV numeric/currency cell into a finite Decimal, or None when blank/unparseable."""
    cleaned = (raw or "").strip()
    if cleaned in _BLANK_NUMERIC_SENTINELS:
        return None
    try:
        val = parse_number(cleaned)
    except ValueError:
        return None
    return val if val.is_finite() else None


def find_header_col(headers: list[str], candidates: tuple[str, ...]) -> int | None:
    """Find column index by exact match first, then substring fallback."""
    for cand in candidates:
        for idx, h in enumerate(headers):
            if h == cand:
                return idx
    for cand in candidates:
        for idx, h in enumerate(headers):
            if cand in h:
                return idx
    return None
