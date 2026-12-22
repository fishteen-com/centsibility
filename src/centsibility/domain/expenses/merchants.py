"""Deterministic merchant/payee name normalization and first-class #tag helpers."""

from __future__ import annotations

import re
from collections.abc import Iterable

_PREFIX_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^(?:pos\s+debit|debit\s+card\s+purchase|visa\s+check\s+card|checkcard)\s+", re.I),
    re.compile(r"^purchase\s+authorized\s+on\s+\d{2}/\d{2}\s+", re.I),
    re.compile(r"^(?:ach\s+(?:debit|withdrawal|credit)|recurring\s+card\s+purchase)\s+", re.I),
    re.compile(r"^(?:sq\s*\*|tst\*\s*|sp\s+|pp\*|paypal\s*\*|aplpay\s+)", re.I),
)

_CANONICAL_MERCHANTS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:amzn\s*mktp|amazon\.com|amazon\s+prime)\b", re.I), "Amazon"),
    (re.compile(r"\bcostco\s+whse\b", re.I), "Costco"),
    (re.compile(r"\btrader\s+joe'?s?\b", re.I), "Trader Joe's"),
    (re.compile(r"\bwholefds\b|\bwhole\s+foods\b", re.I), "Whole Foods"),
    (re.compile(r"\buber\s*\*?\s*eats\b", re.I), "Uber Eats"),
    (re.compile(r"\buber\s*\*?\s*trip\b", re.I), "Uber"),
    (re.compile(r"\bnetflix\.com\b|\bnetflix\b", re.I), "Netflix"),
    (re.compile(r"\bspotify\b", re.I), "Spotify"),
    (re.compile(r"\bapple\.com/bill\b", re.I), "Apple"),
    (re.compile(r"\btarget\s+t-?\d+\b|\btarget\.com\b", re.I), "Target"),
    (re.compile(r"\bstarbucks\b", re.I), "Starbucks"),
    (re.compile(r"\bhome\s+depot\b|\bthe\s+home\s+depot\b", re.I), "The Home Depot"),
    (re.compile(r"\bchevron\b", re.I), "Chevron"),
    (re.compile(r"\bshell\s+oil\b", re.I), "Shell"),
    (re.compile(r"\bdelta\s+air\b", re.I), "Delta Air Lines"),
    (re.compile(r"\bunited\s+airlines?\b", re.I), "United Airlines"),
    (re.compile(r"\bairbnb\b", re.I), "Airbnb"),
)

_TRAILING_NOISE_RE = re.compile(
    r"(?:\s+#\d+.*|\s+\d{4,}.*|\s+[A-Z]{2}\s+\d{5}.*|\s+\*[A-Z0-9]{4,}.*)$"
)
_CARD_NUM_RE = re.compile(r"\b(?:card|xxxx|\*{2,})\s*\d{4}\b", re.I)
_MULTI_SPACE_RE = re.compile(r"\s+")
_TAG_SLUG_RE = re.compile(r"[^a-z0-9_-]+")


def clean_merchant_name(raw_description: str) -> str:
    """Derive a clean, human-readable merchant name from a noisy bank statement string."""
    text = _MULTI_SPACE_RE.sub(" ", raw_description.strip())
    if not text:
        return ""
    for pat, canonical in _CANONICAL_MERCHANTS:
        if pat.search(text):
            return canonical
    cleaned = text
    for prefix_re in _PREFIX_PATTERNS:
        cleaned = prefix_re.sub("", cleaned).strip()
    cleaned = _CARD_NUM_RE.sub("", cleaned).strip()
    cleaned = _TRAILING_NOISE_RE.sub("", cleaned).strip(" -*#/")
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    if not cleaned:
        cleaned = text[:48]
    if cleaned.isupper() or cleaned.islower():
        cleaned = cleaned.title()
    return cleaned[:80]


def normalize_tags(raw: str) -> tuple[str, ...]:
    """Parse comma/space-separated tags (`#tax, reimbursable`) into sorted unique slugs."""
    if not raw or not raw.strip():
        return ()
    seen: dict[str, None] = {}
    for token in re.split(r"[,;\s]+", raw.strip()):
        cleaned = token.strip().lstrip("#").lower()
        cleaned = _TAG_SLUG_RE.sub("-", cleaned).strip("-_")
        if cleaned:
            seen[cleaned[:32]] = None
    return tuple(seen.keys())


def format_tags(tags: Iterable[str]) -> str:
    """Serialize normalized tags as a canonical comma-separated string for SQLite storage."""
    combined = ",".join(t for t in tags if t and t.strip())
    return ",".join(normalize_tags(combined))


def merge_tags(existing_raw: str, added_raw: str) -> str:
    """Union two tag strings preserving order and deduplicating."""
    existing = list(normalize_tags(existing_raw))
    seen = set(existing)
    for tag in normalize_tags(added_raw):
        if tag not in seen:
            existing.append(tag)
            seen.add(tag)
    return ",".join(existing)
