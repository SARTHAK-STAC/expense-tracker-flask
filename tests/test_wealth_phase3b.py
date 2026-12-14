from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import re
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from app import create_app  # noqa: E402
from models import (  # noqa: E402
    InvestmentAsset,
    InvestmentTransaction,
    MarketPriceCache,
    Portfolio,
    User,
    db,
)
from services.market_data import (  # noqa: E402
    InstrumentMatch,
    MarketDataProvider,
    MarketDataRateLimitError,
    MarketDataService,
    MarketDataUnavailableError,
    QuoteResult,
)
from services.subscriptions import change_subscription_plan  # noqa: E402
from services.wealth import compute_wealth_dashboard, compute_xirr  # noqa: E402


class _FailingProvider(MarketDataProvider):
    name = "failing"

    def search_instruments(self, query: str):
        raise MarketDataUnavailableError("Provider offline")

    def fetch_quote(self, symbol: str, exchange: str = "NSE"):
        raise MarketDataRateLimitError("HTTP 429 rate limited")


class _StubProvider(MarketDataProvider):
    name = "stub"

    def search_instruments(self, query: str):
        return [
            InstrumentMatch(
                symbol="NIFTYBEES",
                name="Nippon ETF Nifty",
                exchange="NSE",
                currency="INR",
                asset_type="ETF",
                source="StubMarket",
            )
        ]

    def fetch_quote(self, symbol: str, exchange: str = "NSE"):
        return QuoteResult(
            symbol=symbol.upper(),
            exchange=exchange.upper(),
            price=Decimal("255.500000"),
            currency="INR",
            source="StubMarket",
            as_of=datetime.now(timezone.utc).isoformat(timespec="seconds"),
            history=[{"date": "2026-12-01", "close": "250.00"}],
        )


class WealthPhase3BTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "MAIL_BACKEND": "memory",
            }
        )
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        os.close(self.db_fd)
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def _get_csrf(self, client=None, path="/login"):
        c = client or self.client
        resp = c.get(path)
        match = re.search(
            r'name="csrf_token"\s+value="([^"]+)"', resp.get_data(as_text=True)
        )
        if match:
            return match.group(1)
        with c.session_transaction() as sess:
            return sess.get("_csrf_token", "")

    def _register_and_login(self, username, client=None):
        c = client or self.client
        csrf = self._get_csrf(c, "/signup")
        c.post(
            "/signup",
            data={
                "csrf_token": csrf,
                "username": username,
                "email": f"{username}@example.com",
                "password": "Password123!",
            },
            follow_redirects=True,
        )
        csrf = self._get_csrf(c, "/login")
        c.post(
            "/login",
            data={"csrf_token": csrf, "username": username, "password": "Password123!"},
            follow_redirects=True,
        )
        return self._get_csrf(c, "/wealth")

    def test_investment_crud_cost_basis_fees_partial_sales_and_cash_separation(self):
        csrf = self._register_and_login("investor1")

        # Create portfolio & add asset
        self.client.post(
            "/wealth/portfolios/add",
            data={"csrf_token": csrf, "name": "Core Equity", "base_currency": "INR"},
        )
        with self.app.app_context():
            port = Portfolio.query.filter_by(name="Core Equity").first()
            port_id = port.id

        self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "portfolio_id": str(port_id),
                "symbol": "TCS",
                "name": "Tata Consultancy Services",
                "asset_type": "Stock",
                "exchange": "NSE",
                "currency": "INR",
            },
        )

        # Duplicate asset prevention inside same portfolio
        dup = self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "portfolio_id": str(port_id),
                "symbol": "tcs",
                "name": "TCS Duplicate",
                "asset_type": "Stock",
                "exchange": "NSE",
                "currency": "INR",
            },
            follow_redirects=True,
        )
        self.assertIn("already exists", dup.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(InvestmentAsset.query.count(), 1)
            asset_id = InvestmentAsset.query.first().id

        # Edit asset
        self.client.post(
            f"/wealth/assets/{asset_id}/edit",
            data={
                "csrf_token": csrf,
                "name": "TCS Ltd",
                "asset_type": "Stock",
                "exchange": "NSE",
                "currency": "INR",
                "notes": "Long-term core",
            },
        )

        # Cash DEPOSIT (₹5000) must NOT count as investment profit
        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "portfolio_id": str(port_id),
                "txn_type": "DEPOSIT",
                "units": "1",
                "price_per_unit": "5000",
                "txn_date": "2026-01-01",
            },
        )

        # Multiple purchases with brokerage fees & taxes
        # Buy 1: 10 @ 100 + 10 fee + 5 tax = 1015
        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "BUY",
                "units": "10",
                "price_per_unit": "100",
                "fees": "10",
                "taxes": "5",
                "txn_date": "2026-01-05",
            },
        )
        # Buy 2: 10 @ 120 + 15 fee + 0 tax = 1215 -> Total 20 units, Cost Basis 2230 (111.50/unit)
        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "BUY",
                "units": "10",
                "price_per_unit": "120",
                "fees": "15",
                "taxes": "0",
                "txn_date": "2026-03-01",
            },
        )

        # Partial SELL: 5 @ 150 - 10 fee - 5 tax = 735 proceeds; cost sold = 5 * 111.50 = 557.50
        # Realized gain = 735 - 557.50 = 177.50; remaining = 15 units, cost basis = 1672.50
        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "SELL",
                "units": "5",
                "price_per_unit": "150",
                "fees": "10",
                "taxes": "5",
                "txn_date": "2026-06-01",
            },
        )

        # Oversell protection (20 > 15 held)
        oversell = self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "SELL",
                "units": "20",
                "price_per_unit": "150",
                "txn_date": "2026-06-10",
            },
            follow_redirects=True,
        )
        self.assertIn("exceeds held units", oversell.get_data(as_text=True))

        # Manual price: 140 -> 15 * 140 = 2100.00; Unrealized = 2100 - 1672.50 = 427.50
        self.client.post(
            f"/wealth/assets/{asset_id}/price",
            data={"csrf_token": csrf, "manual_price": "140"},
        )

        with self.app.app_context():
            user = User.query.filter_by(username="investor1").first()
            dash = compute_wealth_dashboard(user.id, portfolio_id=port_id)
            self.assertEqual(dash["total_portfolio_value"], Decimal("2100.00"))
            self.assertEqual(dash["total_invested_cost_basis"], Decimal("1672.50"))
            self.assertEqual(dash["total_realized_gain"], Decimal("177.50"))
            self.assertEqual(dash["total_unrealized_gain"], Decimal("427.50"))
            self.assertEqual(dash["overall_gain"], Decimal("605.00"))
            self.assertEqual(dash["portfolio_cash_balance"], Decimal("5000.00"))
            self.assertIsNotNone(dash["xirr_pct"])

            # Deleting Buy 1 leaves Buy 2 (10 units >= 5 sold), so deleting Buy 1 succeeds,
            # while subsequently deleting Buy 2 would break the June 1 sale -> blocked cleanly.
            buys = (
                InvestmentTransaction.query.filter_by(txn_type="BUY")
                .order_by(InvestmentTransaction.txn_date.asc())
                .all()
            )
            buy1_id, buy2_id = buys[0].id, buys[1].id

        ok_del = self.client.post(
            f"/wealth/transactions/{buy1_id}/delete",
            data={"csrf_token": csrf},
            follow_redirects=True,
        )
        self.assertIn("deleted", ok_del.get_data(as_text=True))

        blocked_del = self.client.post(
            f"/wealth/transactions/{buy2_id}/delete",
            data={"csrf_token": csrf},
            follow_redirects=True,
        )
        self.assertIn("Cannot delete", blocked_del.get_data(as_text=True))

    def test_market_data_caching_stale_indicator_and_provider_failures(self):
        with self.app.app_context():
            # Fresh quote fetch via stub provider
            svc_ok = MarketDataService(provider=_StubProvider(), stale_after_minutes=60, cooldown_seconds=0)
            quote, err = svc_ok.refresh_quote("NIFTYBEES", "NSE")
            self.assertIsNone(err)
            self.assertEqual(quote["price"], Decimal("255.500000"))
            self.assertFalse(quote["is_stale"])

            # Provider failure / rate-limit falls back to cached quote without crashing
            svc_fail = MarketDataService(provider=_FailingProvider(), stale_after_minutes=60, cooldown_seconds=0)
            fallback_quote, fail_err = svc_fail.refresh_quote("NIFTYBEES", "NSE")
            self.assertIn("rate limit", fail_err.lower())
            self.assertEqual(fallback_quote["price"], Decimal("255.500000"))

            # Stale quote detection when cache age > TTL
            row = MarketPriceCache.query.filter_by(symbol="NIFTYBEES", exchange="NSE").first()
            old_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat(timespec="seconds")
            row.fetched_at = old_ts
            db.session.commit()

            stale_quote = svc_fail.get_cached_quote("NIFTYBEES", "NSE")
            self.assertTrue(stale_quote["is_stale"])

            # Search failure falls back to cached instruments without fabricating
            matches, search_err = svc_fail.search_instruments("NIFTY")
            self.assertIsNotNone(search_err)
            self.assertEqual(len(matches), 1)
            self.assertIn("Cached", matches[0]["source"])

        # Verify stale banner renders on /wealth
        csrf = self._register_and_login("marketuser")
        self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "symbol": "NIFTYBEES",
                "name": "Nifty ETF",
                "asset_type": "ETF",
                "exchange": "NSE",
                "currency": "INR",
            },
        )
        with self.app.app_context():
            asset_id = InvestmentAsset.query.first().id
        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "BUY",
                "units": "10",
                "price_per_unit": "240",
                "txn_date": "2026-12-01",
            },
        )
        w_resp = self.client.get("/wealth")
        body = w_resp.get_data(as_text=True)
        self.assertIn("Stale Market Data", body)

    def test_net_worth_integration_without_double_counting_and_isolation_and_currency(self):
        client_a = self.app.test_client()
        client_b = self.app.test_client()

        csrf_a = self._register_and_login("user_alpha", client=client_a)
        csrf_b = self._register_and_login("user_beta", client=client_b)

        # User Alpha sets USD currency
        client_a.post(
            "/account/settings",
            data={
                "csrf_token": csrf_a,
                "currency": "USD",
                "timezone": "America/New_York",
            },
        )

        # Alpha adds manual Bank Balance ($10,000) and Liability ($2,000)
        client_a.post(
            "/net-worth/add",
            data={"csrf_token": csrf_a, "name": "Checking", "bucket": "Bank Balance", "balance": "10000"},
        )
        client_a.post(
            "/net-worth/add",
            data={"csrf_token": csrf_a, "name": "Student Loan", "bucket": "Loans", "balance": "2000"},
        )

        # Alpha creates portfolio & buys 10 AAPL @ $150, manual price $200 -> $2,000 tracked investment
        client_a.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf_a,
                "symbol": "AAPL",
                "name": "Apple Inc",
                "asset_type": "Stock",
                "exchange": "NASDAQ",
                "currency": "USD",
                "manual_price": "200",
            },
        )
        with self.app.app_context():
            aapl_id = InvestmentAsset.query.first().id
            alpha = User.query.filter_by(username="user_alpha").first()
            alpha_id = alpha.id

        client_a.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf_a,
                "asset_id": str(aapl_id),
                "txn_type": "BUY",
                "units": "10",
                "price_per_unit": "150",
                "txn_date": "2026-11-01",
            },
        )

        # Net Worth = (10,000 Bank + 2,000 Tracked Investments) - 2,000 Loan = $10,000.00 (no double counting)
        nw_resp = client_a.get("/net-worth")
        nw_body = nw_resp.get_data(as_text=True)
        self.assertIn("$12,000.00", nw_body)
        self.assertIn("$10,000.00", nw_body)
        self.assertIn("Tracked Investment Portfolios", nw_body)

        # User Beta cannot access Alpha's assets or transactions (IDOR -> 404)
        self.assertEqual(client_b.get(f"/wealth/assets/{aapl_id}/edit").status_code, 404)
        self.assertEqual(
            client_b.post(f"/wealth/assets/{aapl_id}/delete", data={"csrf_token": csrf_b}).status_code,
            404,
        )

        # Pro AI context endpoint gated for Free, allowed for Pro
        self.assertEqual(client_a.get("/wealth/ai-context").status_code, 403)
        with self.app.app_context():
            change_subscription_plan(alpha_id, "pro", provider="manual", duration_days=30)
        ai_ctx = client_a.get("/wealth/ai-context")
        self.assertEqual(ai_ctx.status_code, 200)
        payload = ai_ctx.get_json()
        self.assertEqual(payload["totals"]["portfolio_market_value"], "2000.00")

        # XIRR sanity check
        xirr_val = compute_xirr(
            [
                (date(2025, 1, 1), Decimal("-1000")),
                (date(2026, 1, 1), Decimal("1120")),
            ]
        )
        self.assertIsNotNone(xirr_val)
        self.assertAlmostEqual(float(xirr_val), 12.0, places=1)


if __name__ == "__main__":
    unittest.main()
