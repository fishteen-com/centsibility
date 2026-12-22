"""Modular YAML-driven brokerage CSV format registry and auto-detector.

Loads built-in brokerage schemas from `src/centsibility/data/brokerage_formats.yaml`
and optionally merges user-provided overrides from `CENTSIBILITY_BROKERAGE_FORMATS_YAML`
so new brokerages can be added without modifying Python code.
"""

from __future__ import annotations

import csv
import io
import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from centsibility.config import BrokerageFormat
from centsibility.ingestion.csv_utils import normalize_header, strip_bom

BUILTIN_FORMATS_YAML = Path(__file__).resolve().parent.parent / "data" / "brokerage_formats.yaml"
CUSTOM_FORMATS_ENV = "CENTSIBILITY_BROKERAGE_FORMATS_YAML"


@dataclass(frozen=True)
class BrokerageCsvSpec:
    """Declarative column and date specification for one brokerage tax-lot CSV format."""

    id: str
    label: str
    symbol_cols: tuple[str, ...]
    acquired_cols: tuple[str, ...]
    quantity_cols: tuple[str, ...]
    basis_cols: tuple[str, ...]
    value_cols: tuple[str, ...]
    avg_cost_cols: tuple[str, ...]
    lot_number_cols: tuple[str, ...]
    date_formats: tuple[str, ...]
    notes: str = ""


def _norm_col_tuple(raw: Any, *, field_name: str, fmt_id: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(x, str) and x.strip() for x in raw):
        raise ValueError(
            f"Brokerage format {fmt_id!r} field {field_name!r} must be a list of strings"
        )
    return tuple(normalize_header(x) for x in raw)


def _parse_yaml_doc(
    doc: dict[str, Any],
    *,
    fallback_dates: tuple[str, ...] = (),
    fallback_lot_cols: tuple[str, ...] = (),
) -> tuple[dict[str, BrokerageCsvSpec], tuple[str, ...], tuple[str, ...]]:
    raw_dates = doc.get("default_date_formats")
    default_dates = (
        tuple(str(d) for d in raw_dates) if isinstance(raw_dates, list) else fallback_dates
    )
    raw_lot_cols = doc.get("default_lot_number_columns")
    default_lot_cols = (
        tuple(normalize_header(str(c)) for c in raw_lot_cols)
        if isinstance(raw_lot_cols, list)
        else fallback_lot_cols
    )

    specs: dict[str, BrokerageCsvSpec] = {}
    entries = doc.get("formats", [])
    if not isinstance(entries, list):
        raise ValueError("brokerage_formats.yaml 'formats' must be a list")

    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError("Each brokerage format entry must be a mapping")
        fmt_id = str(entry.get("id", "")).strip().lower()
        if not fmt_id:
            raise ValueError("Brokerage format entry is missing 'id'")
        label = str(entry.get("label", fmt_id.title())).strip() or fmt_id.title()
        cols = entry.get("columns", {})
        if not isinstance(cols, dict):
            raise ValueError(f"Brokerage format {fmt_id!r} 'columns' must be a mapping")

        entry_dates_raw = entry.get("date_formats")
        entry_dates = (
            tuple(str(d) for d in entry_dates_raw)
            if isinstance(entry_dates_raw, list) and entry_dates_raw
            else default_dates
        )
        lot_cols = (
            _norm_col_tuple(cols.get("lot_number"), field_name="lot_number", fmt_id=fmt_id)
            or default_lot_cols
        )

        spec = BrokerageCsvSpec(
            id=fmt_id,
            label=label,
            symbol_cols=_norm_col_tuple(cols.get("symbol"), field_name="symbol", fmt_id=fmt_id),
            acquired_cols=_norm_col_tuple(
                cols.get("acquired"), field_name="acquired", fmt_id=fmt_id
            ),
            quantity_cols=_norm_col_tuple(
                cols.get("quantity"), field_name="quantity", fmt_id=fmt_id
            ),
            basis_cols=_norm_col_tuple(cols.get("basis"), field_name="basis", fmt_id=fmt_id),
            value_cols=_norm_col_tuple(cols.get("value"), field_name="value", fmt_id=fmt_id),
            avg_cost_cols=_norm_col_tuple(
                cols.get("avg_cost"), field_name="avg_cost", fmt_id=fmt_id
            ),
            lot_number_cols=lot_cols,
            date_formats=entry_dates,
            notes=str(entry.get("notes", "")).strip(),
        )
        if not (spec.acquired_cols and spec.quantity_cols and spec.basis_cols):
            raise ValueError(
                f"Brokerage format {fmt_id!r} must define acquired, quantity, and basis columns"
            )
        specs[fmt_id] = spec

    return specs, default_dates, default_lot_cols


@lru_cache(maxsize=4)
def _load_builtin_registry() -> tuple[
    dict[str, BrokerageCsvSpec], tuple[str, ...], tuple[str, ...]
]:
    raw = yaml.safe_load(BUILTIN_FORMATS_YAML.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("Built-in brokerage_formats.yaml must be a YAML mapping")
    return _parse_yaml_doc(raw)


def load_brokerage_registry(
    *, extra_yaml_path: Path | None = None
) -> dict[str, BrokerageCsvSpec]:
    """Load built-in brokerage CSV formats merged with any optional user override YAML."""
    builtin_specs, default_dates, default_lot_cols = _load_builtin_registry()
    merged = dict(builtin_specs)

    override_path = extra_yaml_path
    if override_path is None:
        env_val = os.environ.get(CUSTOM_FORMATS_ENV, "").strip()
        if env_val:
            override_path = Path(env_val)

    if override_path is not None and override_path.is_file():
        extra_raw = yaml.safe_load(override_path.read_text(encoding="utf-8"))
        if isinstance(extra_raw, dict):
            extra_specs, _, _ = _parse_yaml_doc(
                extra_raw,
                fallback_dates=default_dates,
                fallback_lot_cols=default_lot_cols,
            )
            merged.update(extra_specs)

    return merged


def list_brokerage_formats(
    *, extra_yaml_path: Path | None = None
) -> tuple[BrokerageCsvSpec, ...]:
    """Return all registered brokerage CSV format specs in display order."""
    return tuple(load_brokerage_registry(extra_yaml_path=extra_yaml_path).values())


def get_brokerage_spec(
    fmt: BrokerageFormat | str,
    *,
    extra_yaml_path: Path | None = None,
) -> BrokerageCsvSpec:
    """Look up a `BrokerageCsvSpec` by enum value or format id string."""
    key = fmt.value.lower() if isinstance(fmt, BrokerageFormat) else str(fmt).strip().lower()
    registry = load_brokerage_registry(extra_yaml_path=extra_yaml_path)
    if key not in registry:
        known = ", ".join(sorted(registry.keys()))
        raise ValueError(f"Unknown brokerage CSV format {fmt!r}. Supported: {known}")
    return registry[key]


def detect_brokerage_format(
    csv_text: str,
    *,
    extra_yaml_path: Path | None = None,
) -> BrokerageCsvSpec | None:
    """Auto-detect the best-matching YAML brokerage format from CSV header columns."""
    registry = load_brokerage_registry(extra_yaml_path=extra_yaml_path)
    reader = csv.reader(io.StringIO(strip_bom(csv_text)))

    best_spec: BrokerageCsvSpec | None = None
    best_score = -1

    for idx, row in enumerate(reader):
        if idx > 40:
            break
        headers = {normalize_header(cell) for cell in row if cell.strip()}
        if len(headers) < 3:
            continue
        for spec in registry.values():
            has_acq = any(c in headers for c in spec.acquired_cols)
            has_qty = any(c in headers for c in spec.quantity_cols)
            has_basis = any(c in headers for c in spec.basis_cols)
            if not (has_acq and has_qty and has_basis):
                continue
            # Score specificity: primary column matches score higher than fallback aliases
            score = 0
            for cols in (
                spec.acquired_cols,
                spec.quantity_cols,
                spec.basis_cols,
                spec.symbol_cols,
                spec.value_cols,
                spec.avg_cost_cols,
                spec.lot_number_cols,
            ):
                for rank, col_name in enumerate(cols):
                    if col_name in headers:
                        score += 10 if rank == 0 else max(3, 8 - rank)
                        break
            if score > best_score:
                best_score = score
                best_spec = spec

    return best_spec
