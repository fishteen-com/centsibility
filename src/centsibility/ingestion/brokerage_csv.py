"""Read-only brokerage tax-lot parsers for Fidelity, Vanguard, Schwab CSVs & Fidelity web paste.

All monetary and share values deserialize strictly to `Decimal` (zero floats).
"""

from __future__ import annotations

import csv
import io
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from centsibility.config import BrokerageFormat
from centsibility.domain.liquidity_gate import TaxableLotState
from centsibility.ingestion.brokerage_registry import (
    BrokerageCsvSpec,
    detect_brokerage_format,
    get_brokerage_spec,
)
from centsibility.ingestion.csv_utils import normalize_header, parse_date_any, strip_bom
from centsibility.money import ZERO, parse_number, quantize_cents

MISSING_CELLS = frozenset({"", "--", "—", "n/a", "N/A"})
AVG_COST_WARN_RATIO = Decimal("0.01")
PRICE_SPREAD_TOLERANCE = Decimal("1.005")

DATE_FORMATS = (
    "%b-%d-%Y",   # Fidelity: Mar-15-2019
    "%m/%d/%Y",   # Vanguard / Schwab: 04/12/2018
    "%Y-%m-%d",   # Canonical ISO: 2024-02-29
    "%b %d, %Y",  # Alternate broker export: Mar 15, 2019
    "%b %d %Y",   # Alternate broker export: Mar 15 2019
    "%B %d, %Y",  # Full month name: March 15, 2019
    "%m-%d-%Y",   # Hyphenated numeric: 03-15-2019
    "%b/%d/%Y",   # Slashed month name: Mar/15/2019
)

# Matches Fidelity per-position tax-lot CSV title banner, e.g. `AMZN (AMAZON.COM INC)`
_FIDELITY_BANNER_SYMBOL_RE = re.compile(r"^\s*([A-Z][A-Z0-9.\-]{0,9})\s*\(.+\)\s*$")
# Matches Schwab per-position tax-lot CSV title banner, e.g.
# `GOOG Lot Details for  ...748 as of 04:41 AM ET, 11/27/2026`
_SCHWAB_BANNER_SYMBOL_RE = re.compile(
    r"^\s*([A-Z][A-Z0-9.\-]{0,9})\s+(?:-\s*)?(?i:lot\s+details|tax\s+lots)\b"
)
_NON_SYMBOL_BANNER_WORDS = frozenset(
    {"ACCOUNT", "ALL", "MY", "POSITION", "POSITIONS", "TAX", "TOTAL"}
)


def _extract_banner_symbol(rows: list[list[str]], before_idx: int) -> str | None:
    """Detect ticker symbol from preamble lines above the CSV header (Fidelity or Schwab)."""
    for row in rows[:before_idx]:
        non_empty = [cell.strip() for cell in row if cell.strip()]
        if not non_empty:
            continue
        first = non_empty[0]

        schwab_match = _SCHWAB_BANNER_SYMBOL_RE.match(first)
        if schwab_match:
            candidate = schwab_match.group(1).upper()
            if candidate not in _NON_SYMBOL_BANNER_WORDS and not (
                any(ch.isdigit() for ch in candidate) and len(candidate) >= 6
            ):
                return candidate

        if len(non_empty) != 1:
            continue
        match = _FIDELITY_BANNER_SYMBOL_RE.match(first)
        if match:
            candidate = match.group(1).upper()
            # Skip account-number banners like `Z05907910 (Joint WROS - TOD)`
            if any(ch.isdigit() for ch in candidate) and len(candidate) >= 6:
                continue
            return candidate
    return None


def _norm(header: str) -> str:
    return normalize_header(header)


def _parse_date_any(raw: str) -> date | None:
    return parse_date_any(raw, formats=DATE_FORMATS)


@dataclass(frozen=True)
class ParsedTaxLot:
    line: int
    symbol: str
    acquired_on: date
    quantity: Decimal
    cost_basis_total: Decimal
    current_value: Decimal | None = None
    lot_number: str | None = None


@dataclass(frozen=True)
class LotParseResult:
    lots: tuple[ParsedTaxLot, ...]
    ignored_lines: tuple[int, ...]
    warnings: tuple[str, ...]
    detected_symbol: str | None = None
    detected_format: str | None = None


class LotParseError(Exception):
    def __init__(self, errors: list[str]) -> None:
        super().__init__("; ".join(errors))
        self.errors = errors


# ---------------------------------------------------------------------------
# Multiset Lot Diff
# ---------------------------------------------------------------------------

LotKey = tuple[str, date, Decimal, Decimal]


def lot_key(symbol: str, acquired_on: date, quantity: Decimal, cost_basis_total: Decimal) -> LotKey:
    return (symbol.upper(), acquired_on, quantity, cost_basis_total)


@dataclass(frozen=True)
class LotDiff:
    added: tuple[LotKey, ...]
    removed: tuple[LotKey, ...]
    unchanged: tuple[LotKey, ...]


def diff_lots(existing: Iterable[LotKey], incoming: Iterable[LotKey]) -> LotDiff:
    old, new = Counter(existing), Counter(incoming)
    return LotDiff(
        added=tuple(sorted((new - old).elements())),
        removed=tuple(sorted((old - new).elements())),
        unchanged=tuple(sorted((old & new).elements())),
    )


# ---------------------------------------------------------------------------
# YAML-Backed Column Spec Resolution (see brokerage_registry.py)
# ---------------------------------------------------------------------------

LOT_NUMBER_COLS: tuple[str, ...] = (
    "lot number",
    "lot id",
    "tax lot id",
    "lot #",
    "lot_number",
    "lot_id",
    "open lot id",
)


def _find_col(header_map: dict[str, int], candidates: tuple[str, ...]) -> int | None:
    for name in candidates:
        if name in header_map:
            return header_map[name]
    return None


def _parse_optional_number(row: list[str], idx: int | None) -> Decimal | None:
    if idx is None or idx >= len(row):
        return None
    cell = row[idx].strip()
    if cell in MISSING_CELLS:
        return None
    return parse_number(cell)


def _check_avg_cost_warn(avg_cost: Decimal, qty: Decimal, basis: Decimal) -> bool:
    if basis == ZERO:
        return False
    return abs(avg_cost * qty - basis) > basis * AVG_COST_WARN_RATIO


def parse_brokerage_csv(
    csv_text: str,
    fmt: BrokerageFormat | str = "auto",
    *,
    today: date,
    default_symbol: str | None = None,
    extra_yaml_path: Path | None = None,
) -> LotParseResult:
    """Parse brokerage tax-lot CSV text into exact Decimal lots using the YAML format registry."""
    fmt_key = fmt.value.lower() if isinstance(fmt, BrokerageFormat) else str(fmt).strip().lower()
    spec: BrokerageCsvSpec | None
    if fmt_key == "auto":
        spec = detect_brokerage_format(csv_text, extra_yaml_path=extra_yaml_path)
        if spec is None:
            raise LotParseError(
                [
                    "Could not auto-detect brokerage CSV format — "
                    "select a specific brokerage format or use the Canonical schema"
                ]
            )
    else:
        try:
            spec = get_brokerage_spec(fmt_key, extra_yaml_path=extra_yaml_path)
        except ValueError as exc:
            raise LotParseError([str(exc)]) from exc

    date_formats = spec.date_formats or DATE_FORMATS
    lot_num_cols = spec.lot_number_cols or LOT_NUMBER_COLS
    reader = csv.reader(io.StringIO(strip_bom(csv_text)))
    rows = list(reader)

    header_idx: int | None = None
    col_sym: int | None = None
    col_acq: int | None = None
    col_qty: int | None = None
    col_basis: int | None = None
    col_val: int | None = None
    col_avg: int | None = None
    col_lot_no: int | None = None
    banner_symbol: str | None = None
    saw_header_without_symbol = False

    for idx, row in enumerate(rows):
        hmap = {_norm(cell): pos for pos, cell in enumerate(row) if cell.strip()}
        c_acq = _find_col(hmap, spec.acquired_cols)
        c_qty = _find_col(hmap, spec.quantity_cols)
        c_basis = _find_col(hmap, spec.basis_cols)
        c_sym = _find_col(hmap, spec.symbol_cols)
        if c_acq is not None and c_qty is not None and c_basis is not None:
            detected = _extract_banner_symbol(rows, idx) if c_sym is None else None
            if c_sym is None and default_symbol is None and detected is None:
                saw_header_without_symbol = True
                continue
            header_idx = idx
            col_sym = c_sym
            col_acq = c_acq
            col_qty = c_qty
            col_basis = c_basis
            col_val = _find_col(hmap, spec.value_cols)
            col_avg = _find_col(hmap, spec.avg_cost_cols)
            col_lot_no = _find_col(hmap, lot_num_cols)
            banner_symbol = detected
            break

    if header_idx is None or col_acq is None or col_qty is None or col_basis is None:
        if saw_header_without_symbol:
            raise LotParseError(
                [
                    f"Found {spec.id} tax-lot header without a Symbol column — "
                    "enter a Default Symbol or include the ticker banner row"
                ]
            )
        raise LotParseError([f"Could not find a valid {spec.id} tax-lot CSV header row"])

    required_width = max(c for c in (col_sym, col_acq, col_qty, col_basis) if c is not None) + 1
    lots: list[ParsedTaxLot] = []
    ignored: list[int] = []
    errors: list[str] = []
    warnings: list[str] = []

    for idx in range(header_idx + 1, len(rows)):
        line_no = idx + 1
        row = rows[idx]
        if not any(cell.strip() for cell in row):
            continue
        if len(row) <= col_acq:
            ignored.append(line_no)
            continue

        acquired = parse_date_any(row[col_acq], formats=date_formats)
        if acquired is None:
            # Distinguish genuine totals/footer/disclaimer rows from malformed data rows that have
            # a numeric quantity & cost basis alongside a broken date string.
            raw_date = row[col_acq].strip()
            raw_date_l = raw_date.lower()
            looks_like_footer = not raw_date or any(
                k in raw_date_l
                for k in ("total", "summary", "various", "pending", "n/a", "--")
            )
            has_numeric_qty_basis = False
            if not looks_like_footer and len(row) >= required_width:
                try:
                    parse_number(row[col_qty])
                    parse_number(row[col_basis])
                    has_numeric_qty_basis = True
                except ValueError:
                    has_numeric_qty_basis = False
            if has_numeric_qty_basis:
                errors.append(f"Row {line_no}: invalid acquired date {raw_date!r}")
                continue
            ignored.append(line_no)
            continue

        if len(row) < required_width:
            errors.append(f"Row {line_no}: expected >= {required_width} columns, found {len(row)}")
            continue

        symbol_raw = row[col_sym].strip().upper() if col_sym is not None else ""
        fallback_sym = (default_symbol or banner_symbol or "").strip().upper()
        symbol = symbol_raw or fallback_sym
        if not symbol:
            errors.append(f"Row {line_no}: missing ticker symbol")
            continue

        try:
            qty = parse_number(row[col_qty])
            basis = parse_number(row[col_basis])
            cur_val = _parse_optional_number(row, col_val)
            avg_cost = _parse_optional_number(row, col_avg)
        except ValueError as exc:
            errors.append(f"Row {line_no}: {exc}")
            continue

        row_errs: list[str] = []
        if qty <= ZERO:
            row_errs.append(f"Row {line_no}: quantity must be > 0")
        if basis < ZERO:
            row_errs.append(f"Row {line_no}: cost basis cannot be negative")
        if acquired > today:
            row_errs.append(f"Row {line_no}: acquired date {acquired} is in the future")
        if row_errs:
            errors.extend(row_errs)
            continue

        if avg_cost is not None and _check_avg_cost_warn(avg_cost, qty, basis):
            warnings.append(
                f"Row {line_no} ({symbol}): average cost x qty differs >1% from cost basis total"
            )

        lot_no_raw = (
            row[col_lot_no].strip()
            if (col_lot_no is not None and col_lot_no < len(row))
            else ""
        )
        lot_number = lot_no_raw if (lot_no_raw and lot_no_raw not in MISSING_CELLS) else None

        lots.append(
            ParsedTaxLot(
                line=line_no,
                symbol=symbol,
                acquired_on=acquired,
                quantity=qty,
                cost_basis_total=quantize_cents(basis),
                current_value=quantize_cents(cur_val) if cur_val is not None else None,
                lot_number=lot_number,
            )
        )

    if errors:
        raise LotParseError(errors)
    if not lots:
        raise LotParseError([f"No valid tax lots found in {spec.id} CSV"])

    resolved_default = default_symbol.strip().upper() if default_symbol else None
    return LotParseResult(
        lots=tuple(lots),
        ignored_lines=tuple(ignored),
        warnings=tuple(warnings),
        detected_symbol=banner_symbol or resolved_default,
        detected_format=spec.id,
    )


def parse_fidelity_paste(text: str, *, symbol: str, today: date) -> LotParseResult:
    """Parse tab/space-separated Fidelity per-position web paste."""
    lines = text.splitlines()
    spec = get_brokerage_spec(BrokerageFormat.FIDELITY)

    def _split(line: str) -> list[str]:
        if "\t" in line:
            return [c.strip() for c in line.split("\t")]
        return [c.strip() for c in re.split(r"\s{2,}", line.strip())]

    buf = io.StringIO()
    writer = csv.writer(buf)
    for line in lines:
        if line.strip():
            writer.writerow(_split(line))
    _ = spec  # uses Fidelity CSV spec via normalized CSV bridge
    result = parse_brokerage_csv(
        buf.getvalue(),
        BrokerageFormat.FIDELITY,
        today=today,
        default_symbol=symbol,
    )

    # Check implied price spread consistency across pasted rows for same symbol
    prices = [
        lot.current_value / lot.quantity
        for lot in result.lots
        if lot.current_value is not None and lot.quantity > ZERO
    ]
    extra_warnings = list(result.warnings)
    if prices and max(prices) > min(prices) * PRICE_SPREAD_TOLERANCE:
        extra_warnings.append(
            "Current value / quantity differs by >0.5% across rows — check pasted alignment"
        )
    return LotParseResult(
        lots=result.lots,
        ignored_lines=result.ignored_lines,
        warnings=tuple(extra_warnings),
    )


def implied_prices_by_symbol(lots: Iterable[ParsedTaxLot]) -> dict[str, Decimal]:
    """Compute volume-weighted implied price per symbol from lots that include current_value."""
    qty_sum: dict[str, Decimal] = {}
    val_sum: dict[str, Decimal] = {}
    for lot in lots:
        if lot.current_value is None or lot.quantity <= ZERO:
            continue
        qty_sum[lot.symbol] = qty_sum.get(lot.symbol, ZERO) + lot.quantity
        val_sum[lot.symbol] = val_sum.get(lot.symbol, ZERO) + lot.current_value
    return {
        sym: (val_sum[sym] / qty_sum[sym]).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
        for sym in sorted(qty_sum)
        if qty_sum[sym] > ZERO
    }


def load_latest_brokerage_csv(
    brokerage_dir: Path,
    glob_pattern: str,
    fmt: BrokerageFormat,
    *,
    today: date,
) -> tuple[Path, LotParseResult]:
    """Read-only load of the lexicographically latest matching CSV file in `brokerage_dir`."""
    matches = sorted(p for p in brokerage_dir.glob(glob_pattern) if p.is_file())
    if not matches:
        raise FileNotFoundError(
            f"No brokerage lot CSV matching {glob_pattern!r} found in {brokerage_dir}"
        )
    latest = matches[-1]
    result = parse_brokerage_csv(latest.read_text(encoding="utf-8"), fmt, today=today)
    return latest, result


def to_taxable_lot_states(
    lots: Iterable[ParsedTaxLot],
    prices: dict[str, Decimal] | None = None,
    *,
    account_prefix: str = "lot",
) -> tuple[TaxableLotState, ...]:
    """Convert parsed brokerage lots into `TaxableLotState` objects for withdrawal optimization."""
    px_map = prices or {}
    out: list[TaxableLotState] = []
    for idx, lot in enumerate(lots, start=1):
        if lot.symbol in px_map:
            mv = quantize_cents(lot.quantity * px_map[lot.symbol])
        elif lot.current_value is not None:
            mv = lot.current_value
        else:
            mv = lot.cost_basis_total
        out.append(
            TaxableLotState(
                lot_id=f"{account_prefix}_{lot.symbol}_{idx}",
                symbol=lot.symbol,
                acquired_date=lot.acquired_on,
                cost_basis=lot.cost_basis_total,
                market_value=mv,
            )
        )
    return tuple(out)
