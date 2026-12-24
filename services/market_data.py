from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import os
import urllib.error
import urllib.parse
import urllib.request

from models import AssetPrice, FinancialInstrument, MarketPriceCache, db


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
    isin: str | None = None
    amfi_code: str | None = None


@dataclass
class QuoteResult:
    symbol: str
    exchange: str
    price: Decimal
    currency: str
    source: str
    as_of: str
    history: list = field(default_factory=list)
    isin: str | None = None
    amfi_code: str | None = None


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


def parse_amfi_nav_text(raw_text: str) -> list[dict]:
    """Parse official AMFI NAVAll.txt format into structured Decimal records.

    Format: Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date
    """
    records = []
    for line in (raw_text or "").splitlines():
        parts = [p.strip() for p in line.split(";")]
        if len(parts) < 6:
            continue
        code, isin1, _isin2, scheme_name, raw_nav, raw_date = parts[:6]
        if not code.isdigit():
            continue
        nav = _to_decimal(raw_nav)
        if nav is None:
            continue

        iso_date = raw_date
        for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%d-%m-%Y"):
            try:
                iso_date = datetime.strptime(raw_date, fmt).strftime("%Y-%m-%d")
                break
            except ValueError:
                continue

        records.append(
            {
                "amfi_code": code,
                "isin": isin1 if isin1 and isin1 != "-" else None,
                "name": scheme_name,
                "nav": nav,
                "as_of": iso_date,
                "currency": "INR",
                "source": "AMFI India",
            }
        )
    return records


class MarketDataProvider(ABC):
    """Provider-independent market data interface."""

    name: str = "base"

    @abstractmethod
    def search_instruments(self, query: str) -> list[InstrumentMatch]:
        """Search instruments by symbol, scheme code, ISIN, or name."""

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
            "External market data provider is in manual mode. Enter a manual price or configure MARKET_DATA_PROVIDER."
        )


class AMFIMutualFundProvider(MarketDataProvider):
    """India AMFI Mutual Fund NAV provider (official NAVAll.txt feed)."""

    name = "amfi"
    AMFI_URL = "https://www.amfiindia.com/spages/NAVAll.txt"

    def _download_nav_feed(self) -> list[dict]:
        req = urllib.request.Request(
            self.AMFI_URL,
            headers={"User-Agent": "PersonalFinancePlatform/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise MarketDataRateLimitError("AMFI rate limit reached.")
            raise MarketDataUnavailableError(f"AMFI feed unavailable (HTTP {exc.code}).")
        except (urllib.error.URLError, TimeoutError) as exc:
            raise MarketDataUnavailableError(f"AMFI feed unreachable: {exc}")
        return parse_amfi_nav_text(raw)

    def search_instruments(self, query: str) -> list[InstrumentMatch]:
        q = (query or "").strip().lower()
        if not q:
            return []
        rows = self._download_nav_feed()
        matches = []
        for r in rows:
            if (
                q == r["amfi_code"].lower()
                or q in r["name"].lower()
                or (r["isin"] and q == r["isin"].lower())
            ):
                matches.append(
                    InstrumentMatch(
                        symbol=r["amfi_code"],
                        name=r["name"][:120],
                        exchange="AMFI",
                        currency="INR",
                        asset_type="Mutual Fund",
                        source="AMFI India",
                        isin=r["isin"],
                        amfi_code=r["amfi_code"],
                    )
                )
                if len(matches) >= 10:
                    break
        return matches

    def fetch_quote(self, symbol: str, exchange: str = "AMFI") -> QuoteResult:
        clean = (symbol or "").strip().upper()
        rows = self._download_nav_feed()
        for r in rows:
            if r["amfi_code"] == clean or (r["isin"] and r["isin"].upper() == clean):
                return QuoteResult(
                    symbol=r["amfi_code"],
                    exchange="AMFI",
                    price=r["nav"],
                    currency="INR",
                    source="AMFI India",
                    as_of=r["as_of"],
                    isin=r["isin"],
                    amfi_code=r["amfi_code"],
                )
        raise MarketDataUnavailableError(f"Scheme '{symbol}' not found in AMFI NAV feed.")


class RBIReferenceBondProvider(MarketDataProvider):
    """India RBI bond reference metadata provider with manual price fallback."""

    name = "rbi_reference"
    KNOWN_SERIES = (
        InstrumentMatch(
            symbol="SGBFEB32",
            name="Sovereign Gold Bond 2023-24 Series IV",
            exchange="RBI",
            currency="INR",
            asset_type="SGB",
            source="RBI Reference",
            isin="IN0020230184",
        ),
        InstrumentMatch(
            symbol="TBILL91D",
            name="91-Day Government of India Treasury Bill",
            exchange="RBI",
            currency="INR",
            asset_type="Treasury Bill",
            source="RBI Reference",
        ),
        InstrumentMatch(
            symbol="GSEC718",
            name="7.18% Government Security 2033",
            exchange="RBI",
            currency="INR",
            asset_type="Government Bond",
            source="RBI Reference",
            isin="IN0020230085",
        ),
    )

    def search_instruments(self, query: str) -> list[InstrumentMatch]:
        q = (query or "").strip().lower()
        return [
            item
            for item in self.KNOWN_SERIES
            if q in item.symbol.lower()
            or q in item.name.lower()
            or (item.isin and q in item.isin.lower())
        ]

    def fetch_quote(self, symbol: str, exchange: str = "RBI") -> QuoteResult:
        raise MarketDataUnavailableError(
            "Bond market quotes require a licensed bond feed or manual price entry."
        )


class YahooFinanceProvider(MarketDataProvider):
    """Optional external equity/ETF adapter using public chart/search endpoints."""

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


def get_configured_provider(exchange: str = "NSE", asset_type: str = "Stock") -> MarketDataProvider:
    mode = os.environ.get("MARKET_DATA_PROVIDER", "manual").strip().lower()
    ex = (exchange or "").strip().upper()
    if ex == "AMFI" or asset_type == "Mutual Fund":
        if mode in ("amfi", "live", "yahoo"):
            return AMFIMutualFundProvider()
    if ex == "RBI" or asset_type in ("Government Bond", "Treasury Bill", "SDL", "SGB"):
        return RBIReferenceBondProvider()
    if mode == "yahoo":
        return YahooFinanceProvider()
    if mode == "amfi":
        return AMFIMutualFundProvider()
    return ManualMarketProvider()


class MarketDataService:
    """Caching, stale-data labeling, AMFI ingestion, and rate-limited coordinator."""

    def __init__(
        self,
        provider: MarketDataProvider | None = None,
        stale_after_minutes: int | None = None,
        cooldown_seconds: int = 30,
    ):
        self.provider = provider
        self.stale_after_minutes = (
            stale_after_minutes
            if stale_after_minutes is not None
            else int(os.environ.get("MARKET_CACHE_TTL_MINUTES", "60"))
        )
        self.cooldown_seconds = cooldown_seconds

    def _provider_for(self, exchange: str = "NSE", asset_type: str = "Stock") -> MarketDataProvider:
        return self.provider or get_configured_provider(exchange=exchange, asset_type=asset_type)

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

    def store_quote(
        self,
        quote: QuoteResult,
        instrument_id: int | None = None,
        now: datetime | None = None,
    ) -> dict:
        """Persist quote into both MarketPriceCache and AssetPrice audit history."""
        sym = quote.symbol.strip().upper()
        ex = (quote.exchange or "GLOBAL").strip().upper()
        ref = now or _now_utc()
        fetched_iso = ref.isoformat(timespec="seconds")
        hist_str = json.dumps(quote.history or [])

        existing = MarketPriceCache.query.filter_by(symbol=sym, exchange=ex).first()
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

        existing_price = AssetPrice.query.filter_by(
            symbol=sym,
            exchange=ex,
            as_of=quote.as_of,
            source=quote.source,
        ).first()
        if existing_price:
            existing_price.price = quote.price
            existing_price.currency = quote.currency
            existing_price.fetched_at = fetched_iso
            existing_price.history_json = hist_str
            if instrument_id is not None:
                existing_price.instrument_id = instrument_id
        else:
            db.session.add(
                AssetPrice(
                    instrument_id=instrument_id,
                    symbol=sym,
                    exchange=ex,
                    currency=quote.currency,
                    price=quote.price,
                    source=quote.source,
                    as_of=quote.as_of,
                    fetched_at=fetched_iso,
                    is_verified=True,
                    history_json=hist_str,
                )
            )
        db.session.commit()
        return self.get_cached_quote(sym, ex, now=ref)

    def ingest_amfi_nav_text(
        self, raw_text: str, target_codes: set[str] | None = None, now: datetime | None = None
    ) -> int:
        """Ingest parsed AMFI NAV records into AssetPrice & MarketPriceCache."""
        records = parse_amfi_nav_text(raw_text)
        count = 0
        ref = now or _now_utc()
        for r in records:
            code = r["amfi_code"]
            if target_codes and code not in target_codes:
                continue
            inst = FinancialInstrument.query.filter_by(amfi_code=code).first()
            self.store_quote(
                QuoteResult(
                    symbol=code,
                    exchange="AMFI",
                    price=r["nav"],
                    currency="INR",
                    source=r["source"],
                    as_of=r["as_of"],
                    isin=r["isin"],
                    amfi_code=code,
                ),
                instrument_id=inst.id if inst else None,
                now=ref,
            )
            count += 1
        return count

    def refresh_quote(
        self,
        symbol: str,
        exchange: str = "NSE",
        asset_type: str = "Stock",
        instrument_id: int | None = None,
        now: datetime | None = None,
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

        prov = self._provider_for(exchange=ex, asset_type=asset_type)
        try:
            quote = prov.fetch_quote(sym, ex)
        except MarketDataRateLimitError as exc:
            cached = self.get_cached_quote(sym, ex, now=ref)
            return cached, str(exc)
        except MarketDataError as exc:
            cached = self.get_cached_quote(sym, ex, now=ref)
            return cached, str(exc)

        stored = self.store_quote(quote, instrument_id=instrument_id, now=ref)
        return stored, None

    def search_instruments(self, query: str) -> tuple[list[dict], str | None]:
        q = (query or "").strip()
        if not q:
            return [], None

        prov = self._provider_for()
        try:
            matches = prov.search_instruments(q)
            if matches:
                return [
                    {
                        "symbol": m.symbol,
                        "name": m.name,
                        "exchange": m.exchange,
                        "currency": m.currency,
                        "asset_type": m.asset_type,
                        "source": m.source,
                        "isin": m.isin,
                        "amfi_code": m.amfi_code,
                    }
                    for m in matches
                ], None
        except MarketDataError as exc:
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

        # Check RBI bond references + cached instruments when offline
        rbi_matches = RBIReferenceBondProvider().search_instruments(q)
        if rbi_matches:
            return [
                {
                    "symbol": m.symbol,
                    "name": m.name,
                    "exchange": m.exchange,
                    "currency": m.currency,
                    "asset_type": m.asset_type,
                    "source": m.source,
                    "isin": m.isin,
                }
                for m in rbi_matches
            ], None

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


def get_market_provider_status() -> dict:
    """Summarize market data mode, cache health, and licensed integration guidance."""
    mode = os.environ.get("MARKET_DATA_PROVIDER", "manual").strip().lower()
    ttl = int(os.environ.get("MARKET_CACHE_TTL_MINUTES", "60"))
    rows = MarketPriceCache.query.all()
    now = _now_utc()
    stale = 0
    for r in rows:
        dt = _parse_iso(r.fetched_at) or _parse_iso(r.as_of)
        if not dt or ((now - dt).total_seconds() // 60) > ttl:
            stale += 1
    return {
        "configured_mode": mode,
        "cache_ttl_minutes": ttl,
        "cached_symbols": len(rows),
        "stale_symbols": stale,
        "live_fx_enabled": False,
        "amfi_feed_supported": True,
        "rbi_reference_supported": True,
        "licensed_indian_equity_options": [
            "NSE Data & Analytics / BSE Market Data (direct exchange license)",
            "Authorized broker APIs (e.g., Zerodha Kite Connect, Upstox, DhanHQ) for account-authenticated users",
            "Commercial multi-market APIs (e.g., Twelve Data / Finnhub commercial plans)",
        ],
    }
