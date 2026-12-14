from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from models import MarketPriceCache, db


class MarketDataError(Exception):
    """Base error for market data retrieval."""


class MarketDataRateLimitError(MarketDataError):
    """Raised when an external provider or local cooldown rate-limits a request."""


class MarketDataUnavailableError(MarketDataError):
    """Raised when external market data is unavailable or disabled."""


@dataclass
class InstrumentMatch:
    symbol: str
    name: str
    exchange: str
    currency: str
    asset_type: str
    source: str


@dataclass
class QuoteResult:
    symbol: str
    exchange: str
    price: Decimal
    currency: str
    source: str
    as_of: str
    history: list = field(default_factory=list)


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _to_decimal(value) -> Decimal | None:
    try:
        d = Decimal(str(value))
        if d.is_finite() and d > 0:
            return d.quantize(Decimal("0.000001"))
    except (InvalidOperation, ValueError, TypeError):
        pass
    return None


class MarketDataProvider(ABC):
    """Provider-independent market data interface."""

    name: str = "base"

    @abstractmethod
    def search_instruments(self, query: str) -> list[InstrumentMatch]:
        """Search instruments by symbol or name."""

    @abstractmethod
    def fetch_quote(self, symbol: str, exchange: str = "NSE") -> QuoteResult:
        """Fetch latest available price and optional historical close series."""


class ManualMarketProvider(MarketDataProvider):
    """Offline fallback provider; never fabricates prices."""

    name = "manual"

    def search_instruments(self, query: str) -> list[InstrumentMatch]:
        return []

    def fetch_quote(self, symbol: str, exchange: str = "NSE") -> QuoteResult:
        raise MarketDataUnavailableError(
            "External market data provider is set to manual mode. Enter a manual price or configure MARKET_DATA_PROVIDER."
        )


class YahooFinanceProvider(MarketDataProvider):
    """Optional external market data adapter using public chart/search endpoints.

    Note: Respects provider rate limits and attribution; disabled unless
    MARKET_DATA_PROVIDER=yahoo is explicitly configured.
    """

    name = "yahoo"

    def _yahoo_symbol(self, symbol: str, exchange: str) -> str:
        clean = symbol.strip().upper()
        ex = (exchange or "").strip().upper()
        if "." in clean:
            return clean
        if ex == "NSE":
            return f"{clean}.NS"
        if ex == "BSE":
            return f"{clean}.BO"
        return clean

    def search_instruments(self, query: str) -> list[InstrumentMatch]:
        q = (query or "").strip()
        if not q:
            return []
        url = (
            "https://query1.finance.yahoo.com/v1/finance/search?"
            + urllib.parse.urlencode({"q": q, "quotesCount": 8, "newsCount": 0})
        )
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "PersonalFinancePlatform/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise MarketDataRateLimitError("Market data provider rate limit reached.")
            raise MarketDataUnavailableError(f"Market search failed (HTTP {exc.code}).")
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise MarketDataUnavailableError(f"Market search unavailable: {exc}")

        results = []
        type_map = {
            "EQUITY": "Stock",
            "ETF": "ETF",
            "MUTUALFUND": "Mutual Fund",
            "INDEX": "Index Fund",
        }
        for item in data.get("quotes", []):
            sym = (item.get("symbol") or "").strip()
            if not sym:
                continue
            raw_type = (item.get("quoteType") or "").upper()
            exch = (item.get("exchange") or "GLOBAL").upper()
            cur = "INR" if sym.endswith((".NS", ".BO")) else (item.get("currency") or "USD")
            results.append(
                InstrumentMatch(
                    symbol=sym,
                    name=item.get("shortname") or item.get("longname") or sym,
                    exchange=exch,
                    currency=cur,
                    asset_type=type_map.get(raw_type, "Other"),
                    source="Yahoo Finance",
                )
            )
        return results

    def fetch_quote(self, symbol: str, exchange: str = "NSE") -> QuoteResult:
        y_sym = self._yahoo_symbol(symbol, exchange)
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(y_sym)}"
            "?range=3mo&interval=1d"
        )
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "PersonalFinancePlatform/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise MarketDataRateLimitError("Market data provider rate limit reached (HTTP 429).")
            raise MarketDataUnavailableError(f"Quote lookup failed (HTTP {exc.code}).")
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise MarketDataUnavailableError(f"Market data provider unavailable: {exc}")

        try:
            result = data["chart"]["result"][0]
            meta = result["meta"]
            price = _to_decimal(meta.get("regularMarketPrice"))
            if price is None:
                raise MarketDataUnavailableError("Provider returned no valid price.")
            currency = (meta.get("currency") or "USD").upper()
            ts = meta.get("regularMarketTime")
            as_of = (
                datetime.fromtimestamp(int(ts), tz=timezone.utc).isoformat(timespec="seconds")
                if ts
                else _now_utc().isoformat(timespec="seconds")
            )

            timestamps = result.get("timestamp") or []
            closes = (
                (result.get("indicators", {}).get("quote") or [{}])[0].get("close") or []
            )
            history = []
            for t_val, c_val in zip(timestamps, closes):
                dec = _to_decimal(c_val)
                if dec is not None:
                    d_str = datetime.fromtimestamp(int(t_val), tz=timezone.utc).strftime("%Y-%m-%d")
                    history.append({"date": d_str, "close": str(dec)})

            return QuoteResult(
                symbol=symbol.strip().upper(),
                exchange=(exchange or "GLOBAL").strip().upper(),
                price=price,
                currency=currency,
                source="Yahoo Finance",
                as_of=as_of,
                history=history[-90:],
            )
        except (KeyError, IndexError, TypeError) as exc:
            raise MarketDataUnavailableError(f"Unexpected market data payload: {exc}")


def get_configured_provider() -> MarketDataProvider:
    mode = os.environ.get("MARKET_DATA_PROVIDER", "manual").strip().lower()
    if mode == "yahoo":
        return YahooFinanceProvider()
    return ManualMarketProvider()


class MarketDataService:
    """Caching, stale-data labeling, and rate-limited market quote coordinator."""

    def __init__(
        self,
        provider: MarketDataProvider | None = None,
        stale_after_minutes: int | None = None,
        cooldown_seconds: int = 30,
    ):
        self.provider = provider or get_configured_provider()
        self.stale_after_minutes = (
            stale_after_minutes
            if stale_after_minutes is not None
            else int(os.environ.get("MARKET_CACHE_TTL_MINUTES", "60"))
        )
        self.cooldown_seconds = cooldown_seconds

    def get_cached_quote(self, symbol: str, exchange: str = "NSE", now: datetime | None = None) -> dict | None:
        sym = (symbol or "").strip().upper()
        ex = (exchange or "GLOBAL").strip().upper()
        row = MarketPriceCache.query.filter_by(symbol=sym, exchange=ex).first()
        if row is None:
            return None

        ref = now or _now_utc()
        fetched_dt = _parse_iso(row.fetched_at) or _parse_iso(row.as_of)
        age_minutes = (
            max(int((ref - fetched_dt).total_seconds() // 60), 0)
            if fetched_dt
            else self.stale_after_minutes + 1
        )
        is_stale = age_minutes > self.stale_after_minutes

        try:
            history = json.loads(row.history_json or "[]")
        except ValueError:
            history = []

        return {
            "symbol": row.symbol,
            "exchange": row.exchange,
            "price": Decimal(row.price),
            "currency": row.currency,
            "source": row.source,
            "as_of": row.as_of,
            "fetched_at": row.fetched_at,
            "age_minutes": age_minutes,
            "is_stale": is_stale,
            "history": history,
        }

    def refresh_quote(
        self, symbol: str, exchange: str = "NSE", now: datetime | None = None
    ) -> tuple[dict | None, str | None]:
        """Fetch latest quote respecting cooldown; never fabricate or hide stale data."""
        sym = (symbol or "").strip().upper()
        ex = (exchange or "GLOBAL").strip().upper()
        ref = now or _now_utc()

        existing = MarketPriceCache.query.filter_by(symbol=sym, exchange=ex).first()
        if existing:
            last_fetch = _parse_iso(existing.fetched_at)
            if last_fetch and (ref - last_fetch).total_seconds() < self.cooldown_seconds:
                cached = self.get_cached_quote(sym, ex, now=ref)
                return cached, "Rate-limit cooldown active; showing cached quote."

        try:
            quote = self.provider.fetch_quote(sym, ex)
        except MarketDataRateLimitError as exc:
            cached = self.get_cached_quote(sym, ex, now=ref)
            return cached, str(exc)
        except MarketDataError as exc:
            cached = self.get_cached_quote(sym, ex, now=ref)
            return cached, str(exc)

        fetched_iso = ref.isoformat(timespec="seconds")
        hist_str = json.dumps(quote.history or [])
        if existing:
            existing.price = quote.price
            existing.currency = quote.currency
            existing.source = quote.source
            existing.as_of = quote.as_of
            existing.fetched_at = fetched_iso
            existing.history_json = hist_str
        else:
            db.session.add(
                MarketPriceCache(
                    symbol=sym,
                    exchange=ex,
                    currency=quote.currency,
                    price=quote.price,
                    source=quote.source,
                    as_of=quote.as_of,
                    fetched_at=fetched_iso,
                    history_json=hist_str,
                )
            )
        db.session.commit()
        return self.get_cached_quote(sym, ex, now=ref), None

    def search_instruments(self, query: str) -> tuple[list[dict], str | None]:
        q = (query or "").strip()
        if not q:
            return [], None

        try:
            matches = self.provider.search_instruments(q)
            if matches:
                return [
                    {
                        "symbol": m.symbol,
                        "name": m.name,
                        "exchange": m.exchange,
                        "currency": m.currency,
                        "asset_type": m.asset_type,
                        "source": m.source,
                    }
                    for m in matches
                ], None
        except MarketDataError as exc:
            # Fallback to searching cached instruments without fabricating data
            cached_rows = MarketPriceCache.query.filter(
                MarketPriceCache.symbol.ilike(f"%{q}%")
            ).limit(10).all()
            return [
                {
                    "symbol": r.symbol,
                    "name": r.symbol,
                    "exchange": r.exchange,
                    "currency": r.currency,
                    "asset_type": "Other",
                    "source": f"{r.source} (Cached)",
                }
                for r in cached_rows
            ], str(exc)

        cached_rows = MarketPriceCache.query.filter(
            MarketPriceCache.symbol.ilike(f"%{q}%")
        ).limit(10).all()
        return [
            {
                "symbol": r.symbol,
                "name": r.symbol,
                "exchange": r.exchange,
                "currency": r.currency,
                "asset_type": "Other",
                "source": f"{r.source} (Cached)",
            }
            for r in cached_rows
        ], None
