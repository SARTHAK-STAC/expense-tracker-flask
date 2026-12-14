from decimal import Decimal, InvalidOperation, ROUND_HALF_UP


SUPPORTED_CURRENCIES = {
    "INR": {"symbol": "₹", "name": "Indian Rupee"},
    "USD": {"symbol": "$", "name": "US Dollar"},
    "EUR": {"symbol": "€", "name": "Euro"},
    "GBP": {"symbol": "£", "name": "British Pound"},
    "AED": {"symbol": "AED ", "name": "UAE Dirham"},
    "SGD": {"symbol": "S$", "name": "Singapore Dollar"},
    "AUD": {"symbol": "A$", "name": "Australian Dollar"},
    "CAD": {"symbol": "C$", "name": "Canadian Dollar"},
    "JPY": {"symbol": "¥", "name": "Japanese Yen"},
}

SUPPORTED_COUNTRIES = (
    ("IN", "India"),
    ("US", "United States"),
    ("GB", "United Kingdom"),
    ("AE", "United Arab Emirates"),
    ("SG", "Singapore"),
    ("DE", "Germany"),
    ("AU", "Australia"),
    ("CA", "Canada"),
    ("JP", "Japan"),
    ("OTHER", "Other"),
)

SUPPORTED_TIMEZONES = (
    "Asia/Kolkata",
    "UTC",
    "America/New_York",
    "America/Los_Angeles",
    "Europe/London",
    "Europe/Berlin",
    "Asia/Dubai",
    "Asia/Singapore",
    "Australia/Sydney",
    "Asia/Tokyo",
)


def get_currency_symbol(code: str | None) -> str:
    clean = (code or "INR").strip().upper()
    info = SUPPORTED_CURRENCIES.get(clean)
    return info["symbol"] if info else "₹"


def format_currency(amount, code: str | None = "INR", decimals: int = 2) -> str:
    try:
        val = float(amount or 0.0)
    except (TypeError, ValueError):
        val = 0.0
    symbol = get_currency_symbol(code)
    sign = "-" if val < 0 else ""
    abs_val = abs(val)
    if decimals == 0:
        return f"{sign}{symbol}{abs_val:,.0f}"
    return f"{sign}{symbol}{abs_val:,.2f}"


# Configurable reference FX rates to INR (base pivot). Never presented as live market FX.
REFERENCE_RATES_TO_INR = {
    "INR": Decimal("1.0"),
    "USD": Decimal("84.0"),
    "EUR": Decimal("90.0"),
    "GBP": Decimal("106.0"),
    "AED": Decimal("22.87"),
    "SGD": Decimal("62.5"),
    "AUD": Decimal("54.0"),
    "CAD": Decimal("60.0"),
    "JPY": Decimal("0.55"),
}


def convert_currency(
    amount,
    from_currency: str,
    to_currency: str,
    custom_rates_to_inr: dict | None = None,
) -> tuple[Decimal | None, Decimal | None, str]:
    """Convert monetary amount between currencies using Decimal precision.

    Returns (converted_amount, fx_rate, rate_source).
    """
    try:
        dec_amt = Decimal(str(amount))
    except (InvalidOperation, ValueError, TypeError):
        return None, None, "Invalid amount"

    src = (from_currency or "INR").strip().upper()
    dst = (to_currency or "INR").strip().upper()
    if src == dst:
        return dec_amt.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), Decimal("1.0"), "Identity"

    rates = dict(REFERENCE_RATES_TO_INR)
    if custom_rates_to_inr:
        for k, v in custom_rates_to_inr.items():
            try:
                rates[k.upper()] = Decimal(str(v))
            except (InvalidOperation, ValueError, TypeError):
                pass

    if src not in rates or dst not in rates or rates[dst] <= Decimal("0"):
        return None, None, "Rate unavailable"

    rate = (rates[src] / rates[dst]).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
    converted = (dec_amt * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return converted, rate, "Reference FX Table (Estimated)"
