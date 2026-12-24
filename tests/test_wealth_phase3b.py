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
    AssetPrice,
    AssetValuation,
    BondDetails,
    CorporateAction,
    FinancialInstrument,
    FixedDepositDetails,
    InvestmentAsset,
    InvestmentIncome,
    InvestmentLot,
    InvestmentTransaction,
    MarketPriceCache,
    Portfolio,
    User,
    db,
)
from services.currency import convert_currency  # noqa: E402
from services.market_data import (  # noqa: E402
    InstrumentMatch,
    MarketDataProvider,
    MarketDataRateLimitError,
    MarketDataService,
    MarketDataUnavailableError,
    QuoteResult,
    parse_amfi_nav_text,
)
from services.subscriptions import change_subscription_plan  # noqa: E402
from services.wealth import (  # noqa: E402
    compute_twr,
    compute_wealth_dashboard,
    compute_xirr,
)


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

        # Partial SELL: 5 @ 150 - 10 fee - 5 tax = 735 proceeds
        # Under default FIFO: lot 1 (10 @ 101.50/unit) consumes 5 units -> cost sold = 507.50
        # Realized gain = 735 - 507.50 = 227.50; remaining = 15 units, cost basis = 507.50 + 1215 = 1722.50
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

        # Manual price: 140 -> 15 * 140 = 2100.00; FIFO Unrealized = 2100 - 1722.50 = 377.50
        self.client.post(
            f"/wealth/assets/{asset_id}/price",
            data={"csrf_token": csrf, "manual_price": "140"},
        )

        with self.app.app_context():
            user = User.query.filter_by(username="investor1").first()
            dash = compute_wealth_dashboard(user.id, portfolio_id=port_id)
            self.assertEqual(dash["total_portfolio_value"], Decimal("2100.00"))
            self.assertEqual(dash["total_invested_cost_basis"], Decimal("1722.50"))
            self.assertEqual(dash["total_realized_gain"], Decimal("227.50"))
            self.assertEqual(dash["total_unrealized_gain"], Decimal("377.50"))
            self.assertEqual(dash["overall_gain"], Decimal("605.00"))
            self.assertEqual(dash["portfolio_cash_balance"], Decimal("5000.00"))
            self.assertIsNotNone(dash["xirr_pct"])
            open_lots = (
                InvestmentLot.query.filter_by(asset_id=asset_id)
                .order_by(InvestmentLot.acquired_date.asc())
                .all()
            )
            self.assertEqual(len(open_lots), 2)
            self.assertEqual(open_lots[0].remaining_units, Decimal("5.000000"))
            self.assertEqual(open_lots[1].remaining_units, Decimal("10.000000"))

            # Verify configurable WAC method on a separate portfolio
            wac_port = Portfolio(
                user_id=user.id,
                name="WAC Portfolio",
                base_currency="INR",
                cost_basis_method="WAC",
            )
            db.session.add(wac_port)
            db.session.flush()
            wac_asset = InvestmentAsset(
                user_id=user.id,
                portfolio_id=wac_port.id,
                symbol="INFY",
                name="Infosys",
                asset_type="Stock",
                exchange="NSE",
                currency="INR",
                manual_price=Decimal("140"),
            )
            db.session.add(wac_asset)
            db.session.flush()
            db.session.add_all(
                [
                    InvestmentTransaction(
                        user_id=user.id,
                        portfolio_id=wac_port.id,
                        asset_id=wac_asset.id,
                        txn_type="BUY",
                        units=Decimal("10"),
                        price_per_unit=Decimal("100"),
                        fees=Decimal("10"),
                        taxes=Decimal("5"),
                        txn_date="2026-01-05",
                    ),
                    InvestmentTransaction(
                        user_id=user.id,
                        portfolio_id=wac_port.id,
                        asset_id=wac_asset.id,
                        txn_type="BUY",
                        units=Decimal("10"),
                        price_per_unit=Decimal("120"),
                        fees=Decimal("15"),
                        taxes=Decimal("0"),
                        txn_date="2026-03-01",
                    ),
                    InvestmentTransaction(
                        user_id=user.id,
                        portfolio_id=wac_port.id,
                        asset_id=wac_asset.id,
                        txn_type="SELL",
                        units=Decimal("5"),
                        price_per_unit=Decimal("150"),
                        fees=Decimal("10"),
                        taxes=Decimal("5"),
                        txn_date="2026-06-01",
                    ),
                ]
            )
            db.session.commit()
            wac_dash = compute_wealth_dashboard(user.id, portfolio_id=wac_port.id)
            self.assertEqual(wac_dash["total_realized_gain"], Decimal("177.50"))
            self.assertEqual(wac_dash["total_invested_cost_basis"], Decimal("1672.50"))

            # Deleting Buy 1 leaves Buy 2 (10 units >= 5 sold), so deleting Buy 1 succeeds,
            # while subsequently deleting Buy 2 would break the June 1 sale -> blocked cleanly.
            buys = (
                InvestmentTransaction.query.filter_by(asset_id=asset_id, txn_type="BUY")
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

        # Pro metrics endpoint works for Pro Alpha
        pro_metrics = client_a.get("/api/pro/wealth-metrics")
        self.assertEqual(pro_metrics.status_code, 200)
        self.assertEqual(pro_metrics.get_json()["currency"], "USD")

    def test_fixed_deposit_compounding_premature_close_and_bonds_sgb_canonical(self):
        csrf = self._register_and_login("debtinvestor")

        # 1. Fixed Deposit: Rs 100,000 @ 8% quarterly for 1 year
        start_d = (date.today() - timedelta(days=365)).strftime("%Y-%m-%d")
        mat_d = (date.today() + timedelta(days=365)).strftime("%Y-%m-%d")
        resp_fd = self.client.post(
            "/wealth/fixed-deposits/add",
            data={
                "csrf_token": csrf,
                "bank_name": "HDFC Bank",
                "principal": "100000",
                "interest_rate": "8.0",
                "compounding_frequency": "quarterly",
                "payout_type": "cumulative",
                "start_date": start_d,
                "maturity_date": mat_d,
                "tds_deducted": "500",
            },
            follow_redirects=True,
        )
        self.assertEqual(resp_fd.status_code, 200)
        self.assertIn("HDFC Bank", resp_fd.get_data(as_text=True))

        with self.app.app_context():
            fd = FixedDepositDetails.query.first()
            self.assertIsNotNone(fd)
            fd_asset_id = fd.asset_id
            user = User.query.filter_by(username="debtinvestor").first()
            dash = compute_wealth_dashboard(user.id)
            fd_holding = [h for h in dash["holdings"] if h["id"] == fd_asset_id][0]
            # Quarterly compounding for ~1 year @ 8% yields ~8243 interest (total > 108,000)
            self.assertGreater(fd_holding["fd_metrics"]["accrued_interest"], Decimal("8000.00"))
            self.assertEqual(fd_holding["fd_metrics"]["tds_deducted"], Decimal("500.00"))

        # Premature close overrides valuation to actual bank payout
        self.client.post(
            f"/wealth/fixed-deposits/{fd_asset_id}/premature-close",
            data={
                "csrf_token": csrf,
                "close_date": date.today().strftime("%Y-%m-%d"),
                "payout_amount": "106500",
                "tds_deducted": "150",
            },
        )
        with self.app.app_context():
            fd = FixedDepositDetails.query.filter_by(asset_id=fd_asset_id).first()
            self.assertTrue(fd.premature_closed)
            self.assertEqual(fd.tds_deducted, Decimal("650.00"))
            dash = compute_wealth_dashboard(user.id)
            fd_holding = [h for h in dash["holdings"] if h["id"] == fd_asset_id][0]
            self.assertEqual(fd_holding["fd_metrics"]["current_value"], Decimal("106500.00"))
            self.assertEqual(fd_holding["realized_gain"], Decimal("6500.00"))
            self.assertEqual(fd_holding["current_value"], Decimal("0"))

        # 2. Sovereign Gold Bond (SGB): single canonical holding visible in both Bonds & Gold views
        self.client.post(
            "/wealth/bonds/add",
            data={
                "csrf_token": csrf,
                "symbol": "SGBFEB32",
                "name": "Sovereign Gold Bond 2024 Series IV",
                "bond_category": "SGB",
                "issuer": "RBI / Govt of India",
                "face_value": "6263",
                "coupon_rate": "2.50",
                "coupon_frequency": "semi_annual",
                "units": "10",
                "purchase_price": "6263",
                "purchase_date": "2026-01-15",
                "maturity_date": "2032-02-21",
                "isin": "IN0020230150",
            },
        )
        with self.app.app_context():
            self.assertEqual(BondDetails.query.count(), 1)
            self.assertEqual(
                InvestmentAsset.query.filter_by(symbol="SGBFEB32").count(), 1
            )
            self.assertEqual(
                FinancialInstrument.query.filter_by(isin="IN0020230150").count(), 1
            )

        gold_view = self.client.get("/wealth?asset_class=Gold").get_data(as_text=True)
        bonds_view = self.client.get("/wealth?asset_class=Bonds").get_data(as_text=True)
        bonds_mgr = self.client.get("/wealth/bonds").get_data(as_text=True)
        self.assertIn("SGBFEB32", gold_view)
        self.assertIn("SGBFEB32", bonds_view)
        self.assertIn("SGBFEB32", bonds_mgr)

    def test_corporate_actions_audit_corrections_income_amfi_nav_twr_and_fx(self):
        csrf = self._register_and_login("advuser")
        self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "symbol": "HDFCBANK",
                "name": "HDFC Bank",
                "asset_type": "Stock",
                "exchange": "NSE",
                "currency": "INR",
                "manual_price": "1000",
            },
        )
        with self.app.app_context():
            asset_id = InvestmentAsset.query.filter_by(symbol="HDFCBANK").first().id

        # Buy 10 shares @ 1600 on 2026-01-10
        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "BUY",
                "units": "10",
                "price_per_unit": "1600",
                "txn_date": "2026-01-10",
            },
        )

        # Apply 2:1 SPLIT on 2026-02-01 -> 10 units become 20 units @ 800 cost/unit; value @ 1000 = 20,000
        self.client.post(
            "/wealth/corporate-actions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "action_type": "SPLIT",
                "ratio_numerator": "2",
                "ratio_denominator": "1",
                "ex_date": "2026-02-01",
                "notes": "2:1 Split",
            },
        )

        # Record Dividend Rs 500 with Rs 50 TDS separated
        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "DIVIDEND",
                "units": "1",
                "price_per_unit": "500",
                "tds_amount": "50",
                "txn_date": "2026-03-01",
            },
        )

        # Audit-safe edit of the BUY transaction voids original & creates linked replacement
        with self.app.app_context():
            buy_txn = InvestmentTransaction.query.filter_by(
                asset_id=asset_id, txn_type="BUY", is_voided=False
            ).first()
            orig_id = buy_txn.id

        self.client.post(
            f"/wealth/transactions/{orig_id}/edit",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "BUY",
                "units": "12",
                "price_per_unit": "1600",
                "txn_date": "2026-01-10",
                "correction_reason": "Broker contract note showed 12 units",
            },
        )

        with self.app.app_context():
            orig = db.session.get(InvestmentTransaction, orig_id)
            repl = InvestmentTransaction.query.filter_by(parent_txn_id=orig_id).first()
            self.assertTrue(orig.is_voided)
            self.assertIsNotNone(repl)
            self.assertEqual(repl.units, Decimal("12.000000"))

            # After 2:1 split on 12 units -> 24 units held
            user = User.query.filter_by(username="advuser").first()
            dash = compute_wealth_dashboard(user.id)
            holding = dash["holdings"][0]
            self.assertEqual(holding["units"], Decimal("24.000000"))
            self.assertEqual(dash["total_investment_income"], Decimal("500.00"))
            self.assertEqual(dash["total_tds"], Decimal("50.00"))
            self.assertEqual(InvestmentIncome.query.filter_by(user_id=user.id).count(), 1)

            # AMFI NAV parsing & ingestion (offline sample matching AMFI NAVAll.txt format)
            sample_amfi = (
                "Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Net Asset Value;Date\n"
                "Open Ended Schemes(Equity Scheme - Large Cap Fund)\n"
                "119551;INF209K01165;INF209K01157;Aditya Birla Sun Life Frontline Equity Fund - Growth;512.3456;12-Dec-2026\n"
            )
            parsed = parse_amfi_nav_text(sample_amfi)
            self.assertEqual(len(parsed), 1)
            self.assertEqual(parsed[0]["amfi_code"], "119551")
            self.assertEqual(parsed[0]["nav"], Decimal("512.345600"))

            svc = MarketDataService()
            count = svc.ingest_amfi_nav_text(sample_amfi, target_codes={"119551"})
            self.assertEqual(count, 1)
            cached = svc.get_cached_quote("119551", "AMFI")
            self.assertIsNotNone(cached)
            self.assertEqual(cached["price"], Decimal("512.345600"))
            self.assertGreaterEqual(AssetPrice.query.filter_by(symbol="119551").count(), 1)

            # TWR calculation across valuations (100 -> 110 (+10%), then 10% again -> +21.00%)
            v1 = AssetValuation(user_id=user.id, valuation_date="2026-01-01", market_value=Decimal("100"))
            v2 = AssetValuation(user_id=user.id, valuation_date="2026-06-01", market_value=Decimal("110"))
            v3 = AssetValuation(user_id=user.id, valuation_date="2026-12-01", market_value=Decimal("121"))
            twr = compute_twr([v1, v2, v3], [])
            self.assertEqual(twr, Decimal("21.00"))

            # Precision-safe FX conversion returns (converted, rate, attribution)
            inr_val, fx_rate, fx_src = convert_currency(Decimal("100"), "USD", "INR")
            self.assertEqual(inr_val, Decimal("8400.00"))
            self.assertEqual(fx_rate, Decimal("84.000000"))
            self.assertIn("FX", fx_src)

        # Render /wealth (FIFO Open Lots + Split) and /wealth/transactions (Audit link + Income table)
        w_body = self.client.get("/wealth").get_data(as_text=True)
        self.assertIn("Open Purchase Lots", w_body)
        self.assertIn("HDFCBANK", w_body)
        tx_body = self.client.get("/wealth/transactions").get_data(as_text=True)
        self.assertIn("Replaces #", tx_body)
        self.assertIn("Broker contract note showed 12 units", tx_body)
        self.assertIn("Investment Income &amp; TDS Register", tx_body)


if __name__ == "__main__":
    unittest.main()
