from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal, InvalidOperation

ZERO = Decimal("0")
CENT = Decimal("0.01")
MICRO = Decimal("0.000001")
SPEND_UNIT = Decimal("0.00000001")


def to_decimal(value: Decimal | int | float | str | None) -> Decimal:
    if value is None:
        return ZERO
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        # Convert through str to preserve decimal representation from JSON floats
        return Decimal(str(value))
    try:
        return Decimal(value)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"Invalid decimal value: {value!r}") from exc


def to_cents(value: Decimal | int | float | str | None) -> Decimal:
    """Round to 2 decimal places (USD cents) using ROUND_HALF_UP."""
    return to_decimal(value).quantize(CENT, rounding=ROUND_HALF_UP)


def to_micro_dollar_down(value: Decimal | int | float | str | None) -> Decimal:
    """Truncate/round down to 6 decimal places (micro-dollar) for LiteLLM max_budget.

    Design §2.1 / §4.5 / §12: avoids floating-point boundary mismatches where
    spend >= max_budget might wrongly allow requests.
    """
    return to_decimal(value).quantize(MICRO, rounding=ROUND_DOWN)


def to_spend(value: Decimal | int | float | str | None) -> Decimal:
    """Quantize LiteLLM spend baseline to NUMERIC(18,8)."""
    return to_decimal(value).quantize(SPEND_UNIT, rounding=ROUND_HALF_UP)


def format_cents(value: Decimal | int | float | str | None) -> str:
    return f"{to_cents(value):.2f}"


def format_decimal(value: Decimal | int | float | str | None) -> str:
    return str(to_decimal(value))
