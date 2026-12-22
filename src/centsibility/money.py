"""Exact Decimal money arithmetic, broker string parsing, and currency conversion.

No IEEE-754 floats are permitted anywhere in this module.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

ZERO = Decimal("0")
HALF = Decimal("0.5")
ONE = Decimal("1")
TWELVE = Decimal("12")
CENT = Decimal("0.01")
HUNDRED = Decimal("100")

_NUMBER_RE = re.compile(r"(\d+)(?:\.(\d+))?|\.(\d+)")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
MAX_INT_DIGITS = 20
MAX_FRAC_DIGITS = 10


def ensure_decimal(value: Decimal | int | str, *, field_name: str = "value") -> Decimal:
    """Convert int/str/Decimal to a finite Decimal; strictly refuse float and bool."""
    if isinstance(value, bool):
        raise TypeError(f"{field_name} cannot be bool")
    if isinstance(value, float):
        raise TypeError(
            f"{field_name} forbids IEEE-754 float ({value!r}); use Decimal, int, or numeric string"
        )
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            raise ValueError(f"{field_name} cannot be empty")
        try:
            result = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"{field_name} is not a valid Decimal: {value!r}") from exc
    else:
        raise TypeError(f"{field_name} requires Decimal, int, or str; got {type(value).__name__}")

    if not result.is_finite():
        raise ValueError(f"{field_name} must be finite, got {result!r}")
    return result


def parse_number(raw: str) -> Decimal:
    """Parse '$1,234.56', '+$67.41', '-$12.34', '($5.00)', '4.791', '+2.00%' into Decimal."""
    if not isinstance(raw, str):
        raise TypeError(f"parse_number expects str, got {type(raw).__name__}")
    text = raw.strip()
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative = True
        text = text[1:-1].strip()
    if text.startswith("+"):
        text = text[1:]
    elif text.startswith("-"):
        negative = not negative
        text = text[1:]
    text = text.replace("$", "").replace(",", "").removesuffix("%").strip()
    match = _NUMBER_RE.fullmatch(text)
    if not match:
        raise ValueError(f"not a number: {raw[:40]!r}")
    int_part = (match.group(1) or "").lstrip("0")
    frac_part = match.group(2) or match.group(3) or ""
    if len(int_part) > MAX_INT_DIGITS or len(frac_part) > MAX_FRAC_DIGITS:
        raise ValueError("number has too many digits")
    value = Decimal(text)
    return -value if negative else value


def quantize_cents(amount: Decimal) -> Decimal:
    """Round a Decimal amount to exact cents using standard HALF_UP rounding."""
    dec = ensure_decimal(amount, field_name="amount")
    return dec.quantize(CENT, rounding=ROUND_HALF_UP)


def cents_to_decimal(cents: int) -> Decimal:
    """Convert integer cents (e.g., Actual Budget's native format) into exact Decimal dollars."""
    if isinstance(cents, bool) or not isinstance(cents, int):
        raise TypeError(f"cents must be int, got {type(cents).__name__}")
    return (Decimal(cents) / HUNDRED).quantize(CENT, rounding=ROUND_HALF_UP)


def decimal_to_cents(amount: Decimal) -> int:
    """Convert a Decimal dollar amount into exact integer cents."""
    quantized = quantize_cents(amount)
    return int((quantized * HUNDRED).to_integral_exact())


@dataclass(frozen=True)
class Money:
    """Currency-tagged exact Decimal amount."""

    amount: Decimal
    currency: str = "USD"

    def __post_init__(self) -> None:
        checked = ensure_decimal(self.amount, field_name="Money.amount")
        object.__setattr__(self, "amount", checked)
        code = self.currency.strip().upper()
        if not _CURRENCY_RE.fullmatch(code):
            raise ValueError(f"Invalid ISO-4217 currency code: {self.currency!r}")
        object.__setattr__(self, "currency", code)

    def _require_same_currency(self, other: Money) -> None:
        if not isinstance(other, Money):
            raise TypeError(f"Expected Money, got {type(other).__name__}")
        if self.currency != other.currency:
            raise ValueError(f"Currency mismatch: {self.currency} vs {other.currency}")

    def rounded(self) -> Money:
        return Money(quantize_cents(self.amount), self.currency)

    def to_usd(self, fx_usd_per_native: Decimal) -> Money:
        """Convert this Money amount to USD using an exact Decimal USD-per-native FX rate."""
        rate = ensure_decimal(fx_usd_per_native, field_name="fx_usd_per_native")
        if rate <= ZERO:
            raise ValueError(f"FX rate must be positive, got {rate}")
        if self.currency == "USD":
            return self.rounded()
        return Money(quantize_cents(self.amount * rate), "USD")

    def __add__(self, other: Money) -> Money:
        self._require_same_currency(other)
        return Money(self.amount + other.amount, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._require_same_currency(other)
        return Money(self.amount - other.amount, self.currency)

    def __neg__(self) -> Money:
        return Money(-self.amount, self.currency)

    def __mul__(self, factor: Decimal | int) -> Money:
        dec = ensure_decimal(factor, field_name="factor")
        return Money(self.amount * dec, self.currency)

    def __rmul__(self, factor: Decimal | int) -> Money:
        return self.__mul__(factor)

    def __lt__(self, other: Money) -> bool:
        self._require_same_currency(other)
        return self.amount < other.amount

    def __le__(self, other: Money) -> bool:
        self._require_same_currency(other)
        return self.amount <= other.amount

    def __gt__(self, other: Money) -> bool:
        self._require_same_currency(other)
        return self.amount > other.amount

    def __ge__(self, other: Money) -> bool:
        self._require_same_currency(other)
        return self.amount >= other.amount
