"""Shared live market price & trailing dividend yield refresh service.

Consolidates price-refresh orchestration across `/setup/lots`, `/setup/positions`,
and `/portfolio` so cash/money-market valuation, trailing dividend yield sync, and
`touch_sync=False` (preserving real CSV/manual Last Synced dates) stay consistent.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from centsibility.config import TaxBucket
from centsibility.ingestion.positions_csv import CASH_MONEY_MARKET_SYMBOLS
from centsibility.ingestion.prices import PriceProvider, Quote, YahooProvider, to_yahoo_symbol
from centsibility.money import ONE, quantize_cents
from centsibility.storage.db import CentsibilityStore

_PUBLIC_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9.\-]{0,11}$")
_MANUAL_NON_TICKER_SYMBOLS = frozenset({"MANUAL", "CUSTOM", "OTHER", "FUND"})


@dataclass(frozen=True)
class PriceRefreshResult:
    """Outcome counters from a live market price & dividend yield refresh."""

    had_holdings: bool
    lots_updated: int = 0
    positions_updated: int = 0
    tickers_matched: int = 0
    yields_updated: int = 0

    @property
    def total_updated(self) -> int:
        return self.lots_updated + self.positions_updated


async def fetch_live_quotes(
    symbols: Iterable[str],
    *,
    provider: PriceProvider | None = None,
) -> tuple[dict[str, str], dict[str, Quote]]:
    """Fetch live quotes for public ticker symbols, returning `(symbol_map, quotes)`."""
    active_provider: PriceProvider = provider or YahooProvider()
    symbol_map: dict[str, str] = {}
    for raw_sym in symbols:
        sym = raw_sym.upper()
        if (
            sym not in CASH_MONEY_MARKET_SYMBOLS
            and sym not in _MANUAL_NON_TICKER_SYMBOLS
            and _PUBLIC_TICKER_RE.fullmatch(sym) is not None
        ):
            symbol_map[sym] = to_yahoo_symbol(sym)
    quotes = (
        await asyncio.to_thread(active_provider.fetch, list(symbol_map.values()))
        if symbol_map
        else {}
    )
    return symbol_map, quotes


async def refresh_holdings_prices(
    store: CentsibilityStore,
    *,
    provider: PriceProvider | None = None,
    include_lots: bool = True,
    include_positions: bool = True,
) -> PriceRefreshResult:
    """Refresh live market prices for lots/positions without altering Last Synced dates."""
    lots = store.list_lots() if include_lots else []
    positions = store.list_positions() if include_positions else []
    if not lots and not positions:
        return PriceRefreshResult(had_holdings=False)

    all_symbols = {lot.symbol.upper() for lot in lots} | {pos.symbol.upper() for pos in positions}
    symbol_map, quotes = await fetch_live_quotes(all_symbols, provider=provider)

    lots_updated = 0
    yields_updated = 0
    matched_symbols: set[str] = set()

    for lot in lots:
        sym = lot.symbol.upper()
        if sym in CASH_MONEY_MARKET_SYMBOLS:
            new_val = quantize_cents(lot.quantity * ONE)
            store.upsert_lot(
                lot.model_copy(update={"current_price_usd": ONE, "current_value_usd": new_val})
            )
            lots_updated += 1
            matched_symbols.add(sym)
            continue
        yahoo_sym = symbol_map.get(sym)
        if not yahoo_sym:
            continue
        quote = quotes.get(yahoo_sym) or quotes.get(sym)
        if quote is None:
            continue
        updates: dict[str, Any] = {
            "current_price_usd": quote.price,
            "current_value_usd": quantize_cents(lot.quantity * quote.price),
        }
        if quote.trailing_dividend_yield is not None:
            updates["dividend_yield"] = quote.trailing_dividend_yield
            yields_updated += 1
        store.upsert_lot(lot.model_copy(update=updates))
        lots_updated += 1
        matched_symbols.add(sym)

    # Sync value-weighted trailing dividend yields onto taxable brokerage accounts
    # without altering `last_synced_at`, `last_synced_source`, or `updated_at`.
    if yields_updated:
        div_by_acct = store.lots_dividend_yield_by_account()
        for acct in store.list_accounts():
            if acct.tax_bucket is TaxBucket.TAXABLE_BROKERAGE and acct.id in div_by_acct:
                store.update_account_dividend_yield(acct.id, div_by_acct[acct.id])

    positions_updated = 0
    for pos in positions:
        sym = pos.symbol.upper()
        if sym in CASH_MONEY_MARKET_SYMBOLS:
            new_val = quantize_cents(pos.quantity * ONE)
            store.upsert_position(
                pos.model_copy(update={"current_price_usd": ONE, "current_value_usd": new_val})
            )
            positions_updated += 1
            matched_symbols.add(sym)
            continue
        yahoo_sym = symbol_map.get(sym)
        if not yahoo_sym:
            continue
        quote = quotes.get(yahoo_sym) or quotes.get(sym)
        if quote is None:
            continue
        store.upsert_position(
            pos.model_copy(
                update={
                    "current_price_usd": quote.price,
                    "current_value_usd": quantize_cents(pos.quantity * quote.price),
                }
            )
        )
        positions_updated += 1
        matched_symbols.add(sym)

    return PriceRefreshResult(
        had_holdings=True,
        lots_updated=lots_updated,
        positions_updated=positions_updated,
        tickers_matched=len(matched_symbols),
        yields_updated=yields_updated,
    )
