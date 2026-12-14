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
