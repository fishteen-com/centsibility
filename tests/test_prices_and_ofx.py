"""Unit tests for ticker-only YahooProvider privacy and Decimal parsing."""

from __future__ import annotations

import json
from decimal import Decimal

import httpx

from centsibility.ingestion.prices import (
    YahooProvider,
    fx_pair_to_yahoo_symbol,
    resolve_prices_with_fallback,
    to_yahoo_symbol,
)


def test_yahoo_provider_decimal_parsing_and_symbol_only_privacy() -> None:
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        symbol = request.url.path.rsplit("/", 1)[-1]
        if symbol == "VTI":
            meta = {
                "regularMarketPrice": 291.45,
                "regularMarketTime": 1760000000,
                "instrumentType": "ETF",
            }
            # 4 trailing quarterly dividends summing to $4.08 -> 4.08 / 291.45 = 0.0140 (1.40%)
            # plus 1 older (>365d) dividend that must be excluded
            divs = {
                "1": {"amount": 1.02, "date": 1759000000},
                "2": {"amount": 1.02, "date": 1751000000},
                "3": {"amount": 1.02, "date": 1743000000},
                "4": {"amount": 1.02, "date": 1735000000},
                "old": {"amount": 1.02, "date": 1720000000},
            }
            return httpx.Response(
                200,
                text=json.dumps(
                    {"chart": {"result": [{"meta": meta, "events": {"dividends": divs}}]}}
                ),
            )
        if symbol == "AMZN":
            meta = {
                "regularMarketPrice": 210.00,
                "regularMarketTime": 1760000000,
                "instrumentType": "EQUITY",
            }
            return httpx.Response(200, text=json.dumps({"chart": {"result": [{"meta": meta}]}}))
        if symbol in ("EURUSD%3DX", "EURUSD=X"):
            meta = {
                "regularMarketPrice": 1.0842,
                "regularMarketTime": 1760000000,
                "instrumentType": "CURRENCY",
            }
            return httpx.Response(200, text=json.dumps({"chart": {"result": [{"meta": meta}]}}))
        return httpx.Response(404, text="{}")

    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = YahooProvider(client=client)

    fx_sym = fx_pair_to_yahoo_symbol("EUR", "USD")
    assert fx_sym == "EURUSD=X"
    assert to_yahoo_symbol("BRK.B") == "BRK-B"

    quotes = provider.fetch(["VTI", "AMZN", fx_sym, "MISSING"])
    assert quotes["VTI"].price == Decimal("291.45")
    assert isinstance(quotes["VTI"].price, Decimal)
    assert quotes["VTI"].trailing_dividend_yield == Decimal("0.0140")
    assert quotes["AMZN"].trailing_dividend_yield == Decimal("0.0000")
    assert quotes[fx_sym].price == Decimal("1.0842")
    assert quotes[fx_sym].trailing_dividend_yield is None
    assert "MISSING" not in quotes

    # Privacy check: URLs contain only public symbols, never account/balance/lot parameters
    assert len(requested_urls) == 4
    for url in requested_urls:
        assert "query1.finance.yahoo.com/v8/finance/chart/" in url
        assert "balance" not in url.lower()
        assert "basis" not in url.lower()

    # Precedence: manual override > live Yahoo quote > CSV implied fallback
    resolved = resolve_prices_with_fallback(
        tickers=["VTI", "SCHB", "MANUAL"],
        provider=provider,
        manual_overrides={"MANUAL": Decimal("99.99")},
        csv_implied_prices={"VTI": Decimal("280.00"), "SCHB": Decimal("66.00")},
    )
    assert resolved["MANUAL"] == Decimal("99.99")
    assert resolved["VTI"] == Decimal("291.45")  # Yahoo beats CSV implied
    assert resolved["SCHB"] == Decimal("66.00")  # Fallback to CSV when Yahoo misses
