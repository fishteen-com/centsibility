"""Brokerage Positions CSV parser (Fidelity, Vanguard, Schwab, Generic).

Parses ticker + share count + optional price/value rows for retirement & non-taxable accounts
(IRA, 401k, Roth, HSA, Cash/Treasury) without requiring acquisition dates or cost basis.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from centsibility.ingestion.csv_utils import find_header_col, strip_bom, try_parse_decimal
from centsibility.money import ONE, ZERO, quantize_cents

CASH_MONEY_MARKET_SYMBOLS = frozenset(
    {
        "CASH",
        "CORE",
        "FCASH",
        "FDRXX",
        "FZFXX",
        "SPAXX",
        "SPRXX",
        "SWVXX",
        "USD",
        "VMFXX",
        "VMMXX",
    }
)

_SKIP_SYMBOL_PATTERNS = (
    "pending activity",
    "account total",
    "positions total",
    "total",
)

_SYMBOL_CLEAN_RE = re.compile(r"[^A-Z0-9.\-/]+")


class PositionParseError(ValueError):
    """Raised when a brokerage positions CSV cannot be parsed."""


@dataclass(frozen=True)
class ParsedPosition:
    symbol: str
    quantity: Decimal
    current_price_usd: Decimal | None
    current_value_usd: Decimal


@dataclass(frozen=True)
class PositionImportResult:
    positions: tuple[ParsedPosition, ...]
    warnings: tuple[str, ...]
    skipped_rows: int = 0


def _norm_header(cell: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", strip_bom(cell).strip().lower()).strip()


def _find_col(headers: list[str], candidates: tuple[str, ...]) -> int | None:
    return find_header_col(headers, candidates)


def _clean_symbol(raw: str) -> str:
    cleaned = raw.strip().upper().rstrip("*").strip()
    if cleaned in {"CASH & CASH INVESTMENTS", "CASH AND CASH INVESTMENTS"}:
        return "CASH"
    cleaned = _SYMBOL_CLEAN_RE.sub("", cleaned)
    return cleaned


def _try_parse_money(raw: str) -> Decimal | None:
    return try_parse_decimal(raw)


def parse_positions_csv(
    csv_text: str,
    *,
    account_filter: str | None = None,
) -> PositionImportResult:
    """Parse Fidelity, Vanguard, Schwab, or generic brokerage Positions CSV into holdings."""
    rows = list(csv.reader(io.StringIO(strip_bom(csv_text))))
    header_idx: int | None = None
    col_symbol: int | None = None
    col_qty: int | None = None
    col_price: int | None = None
    col_value: int | None = None
    col_acct_num: int | None = None
    col_acct_name: int | None = None

    for idx, row in enumerate(rows[:40]):
        if not row or len(row) < 2:
            continue
        norm = [_norm_header(c) for c in row]
        sym_i = _find_col(norm, ("symbol", "ticker", "ticker symbol", "security"))
        qty_i = _find_col(norm, ("quantity", "shares", "qty", "units", "share quantity"))
        val_i = _find_col(
            norm,
            ("current value", "market value", "total value", "value", "mkt val", "balance"),
        )
        if sym_i is not None and (qty_i is not None or val_i is not None):
            header_idx = idx
            col_symbol = sym_i
            col_qty = qty_i
            col_value = val_i
            col_price = _find_col(
                norm, ("last price", "share price", "price", "current price", "nav")
            )
            col_acct_num = _find_col(norm, ("account number", "account #", "account id"))
            col_acct_name = _find_col(norm, ("account name", "account", "account type"))
            break

    if header_idx is None or col_symbol is None:
        raise PositionParseError(
            "Could not find a valid Positions CSV header row (expected Symbol + Quantity/Value)."
        )

    acct_filter_norm = account_filter.strip().lower() if account_filter else ""
    if acct_filter_norm and col_acct_num is None and col_acct_name is None:
        raise PositionParseError(
            f"Account filter '{account_filter}' was specified, but this Positions CSV has no "
            "Account Number or Account Name column. Clear the filter or upload a single-account "
            "CSV to avoid double-counting holdings across accounts."
        )
    aggregated: dict[str, tuple[Decimal, Decimal | None, Decimal]] = {}
    warnings: list[str] = []
    skipped = 0

    for row in rows[header_idx + 1 :]:
        if not any(cell.strip() for cell in row):
            continue
        # Stop at brokerage legal disclaimer footers (single long prose cell)
        non_empty = [c.strip() for c in row if c.strip()]
        if len(non_empty) == 1 and len(non_empty[0]) > 45:
            break

        if acct_filter_norm:
            acct_tokens = []
            if col_acct_num is not None and col_acct_num < len(row):
                acct_tokens.append(row[col_acct_num].strip().lower())
            if col_acct_name is not None and col_acct_name < len(row):
                acct_tokens.append(row[col_acct_name].strip().lower())
            if acct_tokens and not any(acct_filter_norm in tok for tok in acct_tokens):
                skipped += 1
                continue

        raw_sym = row[col_symbol].strip() if col_symbol < len(row) else ""
        if not raw_sym:
            skipped += 1
            continue
        raw_sym_lower = raw_sym.lower().strip()
        if any(
            pat == raw_sym_lower or raw_sym_lower.startswith(pat) for pat in _SKIP_SYMBOL_PATTERNS
        ):
            skipped += 1
            continue

        symbol = _clean_symbol(raw_sym)
        if not symbol or len(symbol) > 16:
            skipped += 1
            continue

        qty = (
            _try_parse_money(row[col_qty])
            if (col_qty is not None and col_qty < len(row))
            else None
        )
        price = (
            _try_parse_money(row[col_price])
            if (col_price is not None and col_price < len(row))
            else None
        )
        val = (
            _try_parse_money(row[col_value])
            if (col_value is not None and col_value < len(row))
            else None
        )

        # Handle Fidelity/Schwab cash & core money-market rows where quantity is blank
        if qty is None and val is not None and val > ZERO and symbol in CASH_MONEY_MARKET_SYMBOLS:
            qty = quantize_cents(val)
            price = ONE

        if qty is None or qty <= ZERO:
            skipped += 1
            continue

        if val is None or val < ZERO:
            if price is not None and price >= ZERO:
                val = quantize_cents(qty * price)
            elif symbol in CASH_MONEY_MARKET_SYMBOLS:
                price = ONE
                val = quantize_cents(qty)
            else:
                val = ZERO
                warnings.append(
                    f"{symbol}: no price/value in CSV — refresh live ticker prices after import."
                )
        else:
            val = quantize_cents(val)
            if price is None and qty > ZERO and val > ZERO:
                price = (val / qty).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)

        if symbol in aggregated:
            prev_qty, prev_price, prev_val = aggregated[symbol]
            new_qty = prev_qty + qty
            new_val = quantize_cents(prev_val + val)
            aggregated[symbol] = (new_qty, price or prev_price, new_val)
        else:
            aggregated[symbol] = (qty, price, val)

    if not aggregated:
        hint = (
            f" matching account filter '{account_filter}'" if acct_filter_norm else ""
        )
        raise PositionParseError(f"No valid holding rows found{hint} in uploaded Positions CSV.")

    parsed_list = tuple(
        ParsedPosition(
            symbol=sym,
            quantity=qty,
            current_price_usd=price,
            current_value_usd=val,
        )
        for sym, (qty, price, val) in sorted(aggregated.items())
    )
    return PositionImportResult(
        positions=parsed_list,
        warnings=tuple(warnings),
        skipped_rows=skipped,
    )
