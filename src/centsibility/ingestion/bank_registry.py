"""Modular YAML-driven bank & credit-card CSV format registry and auto-detector.

Loads declarative bank CSV schemas from `src/centsibility/data/bank_formats.yaml`
and optionally merges user-provided overrides from `CENTSIBILITY_BANK_FORMATS_YAML`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from centsibility.domain.expenses.models import AccountKind
from centsibility.ingestion.csv_utils import normalize_header

BUILTIN_BANK_FORMATS_YAML = Path(__file__).resolve().parent.parent / "data" / "bank_formats.yaml"
CUSTOM_BANK_FORMATS_ENV = "CENTSIBILITY_BANK_FORMATS_YAML"


@dataclass(frozen=True)
class BankCsvYamlSpec:
    """Declarative YAML specification for a bank or credit-card CSV format."""

    id: str
    label: str
    source_bank: str
    account_kind: AccountKind
    default_account: str
    required_headers: frozenset[str]
    date_col: str
    description_col: str
    amount_col: str | None = None
    debit_col: str | None = None
    credit_col: str | None = None
    category_col: str | None = None
    positive_is_spend: bool = False
    notes: str = ""

    def matches_headers(self, normalized_headers: set[str]) -> bool:
        return bool(self.required_headers) and self.required_headers <= normalized_headers


def _parse_bank_yaml_doc(doc: dict[str, Any]) -> dict[str, BankCsvYamlSpec]:
    entries = doc.get("formats", [])
    if not isinstance(entries, list):
        raise ValueError("bank_formats.yaml 'formats' must be a list")

    specs: dict[str, BankCsvYamlSpec] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Each bank format entry must be a mapping")
        fmt_id = str(entry.get("id", "")).strip().lower()
        if not fmt_id:
            raise ValueError("Bank format entry is missing 'id'")
        label = str(entry.get("label", fmt_id.title())).strip() or fmt_id.title()
        source_bank = str(entry.get("source_bank", fmt_id)).strip() or fmt_id
        raw_kind = str(entry.get("account_kind", "bank")).strip().lower()
        account_kind = (
            AccountKind.CREDIT_CARD if raw_kind == "credit_card" else AccountKind.BANK
        )
        default_account = str(entry.get("default_account", label)).strip() or label
        req_raw = entry.get("required_headers", [])
        if not isinstance(req_raw, list) or not req_raw:
            raise ValueError(f"Bank format {fmt_id!r} must define non-empty 'required_headers'")
        required_headers = frozenset(normalize_header(str(h)) for h in req_raw if str(h).strip())

        date_col = normalize_header(str(entry.get("date_col", "date")))
        desc_col = normalize_header(str(entry.get("description_col", "description")))
        amount_col = (
            normalize_header(str(entry["amount_col"])) if entry.get("amount_col") else None
        )
        debit_col = normalize_header(str(entry["debit_col"])) if entry.get("debit_col") else None
        credit_col = (
            normalize_header(str(entry["credit_col"])) if entry.get("credit_col") else None
        )
        category_col = (
            normalize_header(str(entry["category_col"])) if entry.get("category_col") else None
        )
        if not amount_col and not (debit_col or credit_col):
            raise ValueError(
                f"Bank format {fmt_id!r} must define 'amount_col' or 'debit_col'/'credit_col'"
            )

        specs[fmt_id] = BankCsvYamlSpec(
            id=fmt_id,
            label=label,
            source_bank=source_bank,
            account_kind=account_kind,
            default_account=default_account,
            required_headers=required_headers,
            date_col=date_col,
            description_col=desc_col,
            amount_col=amount_col,
            debit_col=debit_col,
            credit_col=credit_col,
            category_col=category_col,
            positive_is_spend=bool(entry.get("positive_is_spend", False)),
            notes=str(entry.get("notes", "")).strip(),
        )
    return specs


@lru_cache(maxsize=4)
def _load_builtin_bank_registry() -> dict[str, BankCsvYamlSpec]:
    raw = yaml.safe_load(BUILTIN_BANK_FORMATS_YAML.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Built-in bank_formats.yaml must be a YAML mapping")
    return _parse_bank_yaml_doc(raw)


def load_bank_yaml_registry(
    *, extra_yaml_path: Path | None = None
) -> dict[str, BankCsvYamlSpec]:
    """Load built-in YAML bank formats merged with any optional user override YAML."""
    merged = dict(_load_builtin_bank_registry())

    override_path = extra_yaml_path
    if override_path is None:
        env_val = os.environ.get(CUSTOM_BANK_FORMATS_ENV, "").strip()
        if env_val:
            override_path = Path(env_val)

    if override_path is not None and override_path.is_file():
        extra_raw = yaml.safe_load(override_path.read_text(encoding="utf-8"))
        if isinstance(extra_raw, dict):
            merged.update(_parse_bank_yaml_doc(extra_raw))

    return merged


def list_bank_yaml_formats(
    *, extra_yaml_path: Path | None = None
) -> tuple[BankCsvYamlSpec, ...]:
    """Return all registered YAML bank CSV format specs in display order."""
    return tuple(load_bank_yaml_registry(extra_yaml_path=extra_yaml_path).values())


def detect_bank_yaml_format(
    headers: list[str],
    *,
    extra_yaml_path: Path | None = None,
) -> BankCsvYamlSpec | None:
    """Return the most-specific YAML bank format matching `headers`, or None."""
    norm = {normalize_header(h) for h in headers if h.strip()}
    matches = [
        spec
        for spec in load_bank_yaml_registry(extra_yaml_path=extra_yaml_path).values()
        if spec.matches_headers(norm)
    ]
    if not matches:
        return None
    matches.sort(key=lambda s: len(s.required_headers), reverse=True)
    return matches[0]
