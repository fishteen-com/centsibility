"""Per-lot valuation and IRS >1-year holding-period term calculation (pure Decimal)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from centsibility.domain.tax_lots import one_year_after, term_for
from centsibility.money import HUNDRED, ZERO, ensure_decimal, quantize_cents

__all__ = ["LotValuation", "one_year_after", "term_for", "value_lot"]


@dataclass(frozen=True)
class LotValuation:
    market_value: Decimal
    unrealized_gain: Decimal
    gain_pct: Decimal | None


def value_lot(quantity: Decimal, cost_basis_total: Decimal, price: Decimal) -> LotValuation:
    """Compute exact Decimal market value, unrealized gain, and gain % for a single tax lot."""
    qty = ensure_decimal(quantity, field_name="quantity")
    basis = ensure_decimal(cost_basis_total, field_name="cost_basis_total")
    px = ensure_decimal(price, field_name="price")

    market_value = quantize_cents(qty * px)
    gain = quantize_cents(market_value - basis)
    gain_pct = quantize_cents((gain / basis) * HUNDRED) if basis > ZERO else None
    return LotValuation(market_value=market_value, unrealized_gain=gain, gain_pct=gain_pct)
