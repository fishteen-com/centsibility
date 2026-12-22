"""Privacy-preserving market price & spot FX fetcher (ticker/FX symbols ONLY).

Privacy invariant: outbound calls send ONLY public ticker or FX symbols (e.g., `VTI`,
`EURUSD=X`) — never quantities, tax lots, account balances, or personal identities.
Prices are parsed via `json.loads(..., parse_float=Decimal)` so they never pass through float.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol
from urllib.parse import quote

import httpx

from centsibility.money import ONE, ZERO, ensure_decimal

log = logging.getLogger(__name__)

CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
YIELD_QUANT = Decimal("0.0001")
TRAILING_YEAR_SECONDS = 365 * 86400
_DIVIDEND_BEARING_TYPES = frozenset({"EQUITY", "ETF", "MUTUALFUND"})


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: Decimal
    as_of: datetime  # timezone-aware UTC
    trailing_dividend_yield: Decimal | None = None


class PriceProvider(Protocol):
    def fetch(self, symbols: list[str]) -> dict[str, Quote]:
        """Return quotes for the symbols it could price; omit any missing symbols."""
        ...


def to_yahoo_symbol(ticker: str, overrides: dict[str, str] | None = None) -> str:
    """Map broker ticker notation to Yahoo Finance symbol (e.g., `BRK.B` -> `BRK-B`)."""
    clean = ticker.strip().upper()
    if overrides and clean in overrides:
        return overrides[clean]
    return clean.replace(".", "-")


def fx_pair_to_yahoo_symbol(native_currency: str, target_currency: str = "USD") -> str:
    """Build Yahoo spot FX ticker returning target_currency per 1 native_currency (`EURUSD=X`)."""
    return f"{native_currency.strip().upper()}{target_currency.strip().upper()}=X"


class YahooProvider:
    """Fetches public quotes from Yahoo Finance's chart endpoint using exact Decimal parsing."""

    def __init__(self, client: httpx.Client | None = None) -> None:
        self._injected_client = client

    def close(self) -> None:
        if self._injected_client is not None:
            self._injected_client.close()

    def __enter__(self) -> YahooProvider:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def fetch(self, symbols: list[str]) -> dict[str, Quote]:
        if self._injected_client is not None:
            return self._fetch_with_client(self._injected_client, symbols)
        with httpx.Client(
            timeout=10.0,
            headers={"User-Agent": "Mozilla/5.0 (centsibility)"},
        ) as client:
            return self._fetch_with_client(client, symbols)

    def _fetch_with_client(self, client: httpx.Client, symbols: list[str]) -> dict[str, Quote]:
        quotes: dict[str, Quote] = {}
        for symbol in sorted({s.strip() for s in symbols if s.strip()}):
            try:
                response = client.get(
                    CHART_URL.format(symbol=quote(symbol, safe="")),
                    params={"range": "1y", "interval": "1mo", "events": "div"},
                )
                response.raise_for_status()
                payload = json.loads(response.text, parse_float=Decimal)
                result = payload["chart"]["result"][0]
                meta = result["meta"]
                price = ensure_decimal(meta["regularMarketPrice"], field_name="regularMarketPrice")
                if price <= ZERO:
                    raise ValueError("non-positive price")
                market_ts = int(meta["regularMarketTime"])
                as_of = datetime.fromtimestamp(market_ts, tz=UTC)
                trailing_yield = self._extract_trailing_dividend_yield(
                    result=result, meta=meta, price=price, market_ts=market_ts
                )
            except (
                httpx.HTTPError,
                KeyError,
                IndexError,
                TypeError,
                ValueError,
                ArithmeticError,
            ):
                log.warning("yahoo: no quote available for symbol %s", symbol)
                continue
            quotes[symbol] = Quote(
                symbol=symbol,
                price=price,
                as_of=as_of,
                trailing_dividend_yield=trailing_yield,
            )
        return quotes

    @staticmethod
    def _extract_trailing_dividend_yield(
        *,
        result: dict[str, object],
        meta: dict[str, object],
        price: Decimal,
        market_ts: int,
    ) -> Decimal | None:
        """Compute exact-Decimal trailing 12-month dividend yield from Yahoo chart events."""
        events = result.get("events")
        divs = events.get("dividends") if isinstance(events, dict) else None
        if isinstance(divs, dict) and divs:
            cutoff_ts = market_ts - TRAILING_YEAR_SECONDS
            annual_div = ZERO
            for entry in divs.values():
                if not isinstance(entry, dict) or "amount" not in entry:
                    continue
                d_ts_raw = entry.get("date")
                if d_ts_raw is not None:
                    d_ts = int(d_ts_raw)
                    if d_ts <= cutoff_ts or d_ts > market_ts:
                        continue
                amt = ensure_decimal(entry["amount"], field_name="dividend_amount")
                if amt > ZERO:
                    annual_div += amt
            raw_yield = (annual_div / price).quantize(YIELD_QUANT, rounding=ROUND_HALF_UP)
            return min(ONE, max(ZERO, raw_yield))

        inst_type = str(meta.get("instrumentType", "")).upper()
        if inst_type in _DIVIDEND_BEARING_TYPES or isinstance(events, dict):
            return ZERO.quantize(YIELD_QUANT, rounding=ROUND_HALF_UP)
        return None


def resolve_prices_with_fallback(
    *,
    tickers: list[str],
    provider: PriceProvider | None = None,
    manual_overrides: dict[str, Decimal] | None = None,
    csv_implied_prices: dict[str, Decimal] | None = None,
    symbol_overrides: dict[str, str] | None = None,
) -> dict[str, Decimal]:
    """Resolve best price per ticker: manual override > live Yahoo quote > CSV/paste implied."""
    manual = manual_overrides or {}
    implied = csv_implied_prices or {}

    need_live = [t for t in sorted(set(tickers)) if t not in manual]
    live_quotes: dict[str, Quote] = {}
    if provider is not None and need_live:
        yahoo_map = {t: to_yahoo_symbol(t, symbol_overrides) for t in need_live}
        try:
            fetched = provider.fetch(sorted(set(yahoo_map.values())))
        except Exception:
            log.warning("price provider failed; falling back to CSV/implied prices")
            fetched = {}
        for ticker, ysym in yahoo_map.items():
            if ysym in fetched:
                live_quotes[ticker] = fetched[ysym]

    resolved: dict[str, Decimal] = {}
    for ticker in sorted(set(tickers)):
        if ticker in manual:
            resolved[ticker] = ensure_decimal(manual[ticker], field_name=f"manual[{ticker}]")
        elif ticker in live_quotes:
            resolved[ticker] = live_quotes[ticker].price
        elif ticker in implied:
            resolved[ticker] = ensure_decimal(implied[ticker], field_name=f"implied[{ticker}]")
    return resolved
