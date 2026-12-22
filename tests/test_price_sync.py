"""Tests for the shared live market price & dividend yield refresh service."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from centsibility.config import TaxBucket
from centsibility.ingestion.prices import PriceProvider, Quote
from centsibility.services.price_sync import refresh_holdings_prices
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import UiAccount, UiPosition, UiTaxLot


class _StubPriceProvider(PriceProvider):
    def __init__(self, quotes: dict[str, Quote]) -> None:
        self._quotes = quotes

    def fetch(self, symbols: list[str]) -> dict[str, Quote]:
        return {s: self._quotes[s] for s in symbols if s in self._quotes}


def test_refresh_holdings_prices_updates_lots_positions_cash_and_preserves_sync_date(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "price_sync.db"
    store = CentsibilityStore(db_path=db_path)

    store.upsert_account(
        UiAccount(
            id="acct_tax",
            name="Taxable",
            owner_id="primary",
            tax_bucket=TaxBucket.TAXABLE_BROKERAGE,
            balance_usd=Decimal("0.00"),
            asset_class_weights={"us_equity": Decimal("1.0")},
        )
    )
    store.upsert_account(
        UiAccount(
            id="acct_ira",
            name="Traditional IRA",
            owner_id="primary",
            tax_bucket=TaxBucket.TRADITIONAL_IRA,
            balance_usd=Decimal("0.00"),
            asset_class_weights={"us_equity": Decimal("1.0")},
        )
    )
    store.upsert_lot(
        UiTaxLot(
            id="lot_vti",
            account_id="acct_tax",
            symbol="VTI",
            acquired_date=date(2022, 1, 15),
            quantity=Decimal("10"),
            cost_basis_usd=Decimal("2000.00"),
            current_price_usd=Decimal("200.00"),
            current_value_usd=Decimal("2000.00"),
        )
    )
    store.upsert_position(
        UiPosition(
            id="pos_vxus",
            account_id="acct_ira",
            symbol="VXUS",
            quantity=Decimal("20"),
            current_price_usd=Decimal("50.00"),
            current_value_usd=Decimal("1000.00"),
        )
    )
    store.upsert_position(
        UiPosition(
            id="pos_cash",
            account_id="acct_ira",
            symbol="SPAXX",
            quantity=Decimal("500.00"),
            current_price_usd=Decimal("1.00"),
            current_value_usd=Decimal("500.00"),
        )
    )

    # Simulate upgraded DB where last_synced_at was NULL and updated_at is 60 days old
    old_ts = (datetime.now(UTC) - timedelta(days=60)).isoformat()
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "UPDATE accounts SET updated_at = ?, last_synced_at = NULL, "
            "last_synced_source = 'manual' WHERE id = 'acct_tax'",
            (old_ts,),
        )

    provider = _StubPriceProvider(
        {
            "VTI": Quote(
                symbol="VTI",
                price=Decimal("285.00"),
                as_of=datetime(2026, 11, 30, tzinfo=UTC),
                trailing_dividend_yield=Decimal("0.0145"),
            ),
            "VXUS": Quote(
                symbol="VXUS",
                price=Decimal("64.50"),
                as_of=datetime(2026, 11, 30, tzinfo=UTC),
            ),
        }
    )

    res = asyncio.run(refresh_holdings_prices(store, provider=provider))
    assert res.had_holdings is True
    assert res.lots_updated == 1
    assert res.positions_updated == 2  # VXUS + SPAXX ($1.00 money market)
    assert res.yields_updated == 1
    assert res.tickers_matched == 3

    vti = store.get_lot("lot_vti")
    assert vti is not None and vti.current_value_usd == Decimal("2850.00")
    vxus = store.get_position("pos_vxus")
    assert vxus is not None and vxus.current_value_usd == Decimal("1290.00")

    # Dividend yield synced onto taxable account WITHOUT overwriting last_synced_at or updated_at
    tax_acct = store.get_account("acct_tax")
    assert tax_acct is not None and tax_acct.dividend_yield == Decimal("0.0145")
    sync_ts, sync_src = store.account_last_synced_map()["acct_tax"]
    assert sync_ts == old_ts
    assert sync_src == "manual"
