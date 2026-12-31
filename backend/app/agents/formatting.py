"""Decimal rounding for presentation only. Keep raw values for ranking and comparisons."""

from decimal import Decimal, ROUND_HALF_UP


def display_decimal(value: int | float | Decimal | str, digits: int = 2, *, percent: bool = False) -> Decimal:
    """Convert a ratio to percent before rounding, when requested."""
    amount = Decimal(str(value))
    if not amount.is_finite():
        return amount
    if percent:
        amount *= 100
    if isinstance(value, float) and digits < 8:
        # A floating SUM can land a few ulps below the half-cent boundary.
        amount = amount.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP)
    result = amount.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return result if result else abs(result)
