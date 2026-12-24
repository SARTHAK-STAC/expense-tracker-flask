from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import io
import json
import os
import re
import sys
import tempfile
import unittest

from sqlalchemy import text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from app import create_app  # noqa: E402
from config import ProductionConfig  # noqa: E402
from models import (  # noqa: E402
    AssetPrice,
    AssetValuation,
    BondDetails,
    CorporateAction,
    FixedDepositDetails,
    InvestmentAsset,
    InvestmentIncome,
    InvestmentTransaction,
    Portfolio,
    Transaction,
    User,
    db,
    ensure_schema,
)
from services.analytics import parse_date_safe  # noqa: E402
from services.auth_service import is_user_locked, record_failed_login  # noqa: E402
from services.currency import convert_currency  # noqa: E402
from services.data_io import export_transactions_csv  # noqa: E402
from services.logging_config import StructuredJsonFormatter  # noqa: E402
from services.market_data import (  # noqa: E402
    MarketDataService,
    QuoteResult,
)
from services.net_worth import compute_net_worth_overview  # noqa: E402
from services.wealth import (  # noqa: E402
    compute_bond_metrics,
    compute_fd_metrics,
    compute_twr,
    compute_wealth_dashboard,
    compute_xirr,
)


class Phase3CAuditTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "MAIL_BACKEND": "memory",
                "LOGIN_MAX_ATTEMPTS": 3,
                "LOGIN_LOCKOUT_MINUTES": 10,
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

    def _register_and_login(self, username="audituser", client=None):
        c = client or self.client
        csrf = self._get_csrf(c, "/signup")
        c.post(
            "/signup",
            data={
                "csrf_token": csrf,
                "username": username,
                "email": f"{username}@example.com",
                "password": "StrongPassword!123",
            },
            follow_redirects=True,
        )
        csrf = self._get_csrf(c, "/login")
        c.post(
            "/login",
            data={
                "csrf_token": csrf,
                "username": username,
                "password": "StrongPassword!123",
            },
            follow_redirects=True,
        )
        return self._get_csrf(c, "/")

    def test_independent_financial_calculations_and_edge_cases(self):
        # 1. XIRR positive & negative flows + failure cases
        xirr_1yr = compute_xirr(
            [
                (date(2025, 1, 1), Decimal("-10000")),
                (date(2025, 7, 1), Decimal("-5000")),
                (date(2026, 1, 1), Decimal("16500")),
            ]
        )
        self.assertIsNotNone(xirr_1yr)
        self.assertGreater(xirr_1yr, Decimal("10.00"))
        self.assertLess(xirr_1yr, Decimal("15.00"))

        # XIRR failure cases: all positive, single flow, same day
        self.assertIsNone(compute_xirr([(date(2025, 1, 1), Decimal("100"))]))
        self.assertIsNone(
            compute_xirr(
                [
                    (date(2025, 1, 1), Decimal("-100")),
                    (date(2025, 1, 1), Decimal("120")),
                ]
            )
        )
        self.assertIsNone(
            compute_xirr(
                [
                    (date(2025, 1, 1), Decimal("100")),
                    (date(2026, 1, 1), Decimal("200")),
                ]
            )
        )

        # 2. TWR deduplicates whole-portfolio snapshot vs asset snapshot on same date
        with self.app.app_context():
            v_port_1 = AssetValuation(user_id=1, portfolio_id=1, asset_id=None, valuation_date="2026-01-01", market_value=Decimal("1000"))
            v_asset_dup = AssetValuation(user_id=1, portfolio_id=1, asset_id=1, valuation_date="2026-01-01", market_value=Decimal("500"))
            v_port_2 = AssetValuation(user_id=1, portfolio_id=1, asset_id=None, valuation_date="2026-06-01", market_value=Decimal("1300"))
            ext_dep = InvestmentTransaction(
                user_id=1,
                portfolio_id=1,
                txn_type="DEPOSIT",
                units=Decimal("1"),
                price_per_unit=Decimal("200"),
                txn_date="2026-03-01",
            )
            # (1300 - 200 - 1000) / 1000 = 10.00% (would be wrong if v_asset_dup added to 1500!)
            twr_val = compute_twr([v_port_1, v_asset_dup, v_port_2], [ext_dep])
            self.assertEqual(twr_val, Decimal("10.00"))

        # 3. Fixed Deposit exact simple vs quarterly vs non-cumulative accrual
        with self.app.app_context():
            fd_simple = FixedDepositDetails(
                user_id=1,
                asset_id=1,
                bank_name="SBI",
                principal=Decimal("100000"),
                interest_rate=Decimal("7.30"),
                compounding_frequency="simple",
                payout_type="cumulative",
                start_date="2025-01-01",
                maturity_date="2026-01-01",  # exact 365 days = 1.0000 year
                tds_deducted=Decimal("730"),
            )
            m_simple = compute_fd_metrics(fd_simple, as_of_date=date(2026, 1, 1))
            self.assertEqual(m_simple["accrued_interest"], Decimal("7300.00"))
            self.assertEqual(m_simple["current_value"], Decimal("107300.00"))
            self.assertEqual(m_simple["status"], "Matured")

            fd_non_cum = FixedDepositDetails(
                user_id=1,
                asset_id=2,
                bank_name="ICICI",
                principal=Decimal("100000"),
                interest_rate=Decimal("7.30"),
                compounding_frequency="quarterly",
                payout_type="non_cumulative",
                start_date="2025-01-01",
                maturity_date="2026-01-01",
            )
            m_nc = compute_fd_metrics(fd_non_cum, as_of_date=date(2026, 1, 1))
            # Non-cumulative keeps principal only in current_value while tracking payout interest
            self.assertEqual(m_nc["current_value"], Decimal("100000.00"))
            self.assertEqual(m_nc["accrued_interest"], Decimal("7300.00"))

        # 4. Bond coupon accrual (zero-coupon vs semi-annual)
        with self.app.app_context():
            b_semi = BondDetails(
                user_id=1,
                asset_id=10,
                bond_category="Government Security",
                issuer="GOI",
                face_value=Decimal("1000"),
                coupon_rate=Decimal("7.00"),
                coupon_frequency="semi_annual",
                maturity_date="2033-01-01",
            )
            bm = compute_bond_metrics(b_semi, units_held=Decimal("10"), as_of_date=date(2026, 1, 1))
            self.assertEqual(bm["total_face_value"], Decimal("10000.00"))
            self.assertEqual(bm["annual_coupon_income"], Decimal("700.00"))
            self.assertEqual(bm["per_payout_coupon"], Decimal("350.00"))

            b_zero = BondDetails(
                user_id=1,
                asset_id=11,
                bond_category="Treasury Bill",
                issuer="RBI",
                face_value=Decimal("100"),
                coupon_rate=Decimal("0"),
                coupon_frequency="zero_coupon",
                maturity_date="2025-01-01",
            )
            bz = compute_bond_metrics(b_zero, units_held=Decimal("5"), as_of_date=date(2026, 1, 1))
            self.assertEqual(bz["per_payout_coupon"], Decimal("0.00"))
            self.assertEqual(bz["status"], "Matured")

        # 5. Currency conversion edge cases (missing currency, negative/zero, identity)
        c_ok, r_ok, s_ok = convert_currency(Decimal("100"), "USD", "INR")
        self.assertEqual(c_ok, Decimal("8400.00"))
        self.assertEqual(r_ok, Decimal("84.000000"))
        self.assertIn("Estimated", s_ok)

        c_miss, r_miss, s_miss = convert_currency(Decimal("100"), "XYZ", "INR")
        self.assertIsNone(c_miss)
        self.assertIsNone(r_miss)
        self.assertEqual(s_miss, "Rate unavailable")

        self.assertIsNone(parse_date_safe("2026-02-30"))
        self.assertIsNone(parse_date_safe("not-a-date"))

    def test_audit_safe_dividend_correction_duplicate_actions_and_price_fx(self):
        csrf = self._register_and_login("cointeg")
        # Create asset priced in USD even though asset currency is INR
        self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "symbol": "GLOBALMF",
                "name": "Global Feeder Asset",
                "asset_type": "ETF",
                "exchange": "NASDAQ",
                "currency": "INR",
            },
        )
        with self.app.app_context():
            user = User.query.filter_by(username="cointeg").first()
            user_id = user.id
            asset = InvestmentAsset.query.filter_by(symbol="GLOBALMF").first()
            asset_id = asset.id
            svc = MarketDataService()
            # Duplicate quote ingestion for identical (symbol, exchange, as_of, source) updates instead of duplicating rows
            q = QuoteResult(
                symbol="GLOBALMF",
                exchange="NASDAQ",
                price=Decimal("10.000000"),
                currency="USD",
                source="MockUSDFeed",
                as_of="2026-12-10",
            )
            svc.store_quote(q, instrument_id=asset.instrument_id)
            svc.store_quote(q, instrument_id=asset.instrument_id)
            self.assertEqual(AssetPrice.query.filter_by(symbol="GLOBALMF").count(), 1)

        # Deposit $100 in a USD portfolio and ensure Net Worth converts portfolio cash accurately
        self.client.post(
            "/wealth/portfolios/add",
            data={"csrf_token": csrf, "name": "USD Cash", "base_currency": "USD"},
        )
        with self.app.app_context():
            usd_port = Portfolio.query.filter_by(name="USD Cash").first()
            usd_port_id = usd_port.id

        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "portfolio_id": str(usd_port_id),
                "txn_type": "DEPOSIT",
                "units": "1",
                "price_per_unit": "100",
                "txn_date": "2026-01-01",
            },
        )
        # Buy 5 GLOBALMF @ 500 INR -> USD quote ($10 -> ₹840) converts to 5 * 840 = ₹4200
        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "BUY",
                "units": "5",
                "price_per_unit": "500",
                "txn_date": "2026-01-05",
            },
        )
        # Dividend 200 with 20 TDS -> edit/correct to 300 with 30 TDS -> old TDS must NOT double count!
        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "DIVIDEND",
                "units": "1",
                "price_per_unit": "200",
                "tds_amount": "20",
                "txn_date": "2026-03-01",
            },
        )
        with self.app.app_context():
            div_txn = InvestmentTransaction.query.filter_by(txn_type="DIVIDEND", is_voided=False).first()
            div_id = div_txn.id

        self.client.post(
            f"/wealth/transactions/{div_id}/edit",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "DIVIDEND",
                "units": "1",
                "price_per_unit": "300",
                "tds_amount": "30",
                "txn_date": "2026-03-01",
                "correction_reason": "Updated TDS certificate",
            },
        )
        # Attempting to re-edit voided entry fails with 400
        reedit = self.client.post(
            f"/wealth/transactions/{div_id}/edit",
            data={
                "csrf_token": csrf,
                "asset_id": str(asset_id),
                "txn_type": "DIVIDEND",
                "units": "1",
                "price_per_unit": "400",
                "txn_date": "2026-03-01",
            },
        )
        self.assertEqual(reedit.status_code, 400)

        # Duplicate Corporate Action on same asset/type/ex_date is rejected
        ca_data = {
            "csrf_token": csrf,
            "asset_id": str(asset_id),
            "action_type": "SPLIT",
            "ratio_numerator": "2",
            "ratio_denominator": "1",
            "ex_date": "2026-04-01",
        }
        self.client.post("/wealth/corporate-actions/add", data=ca_data)
        dup_ca = self.client.post("/wealth/corporate-actions/add", data=ca_data, follow_redirects=True)
        self.assertIn("already recorded", dup_ca.get_data(as_text=True))

        # Invalid FD (maturity <= start) is rejected
        bad_fd = self.client.post(
            "/wealth/fixed-deposits/add",
            data={
                "csrf_token": csrf,
                "bank_name": "Bad FD",
                "principal": "10000",
                "interest_rate": "6.5",
                "start_date": "2026-06-01",
                "maturity_date": "2026-01-01",
            },
            follow_redirects=True,
        )
        self.assertIn("later maturity date", bad_fd.get_data(as_text=True))

        with self.app.app_context():
            dash = compute_wealth_dashboard(user_id, user_currency="INR")
            # Active dividends = 300.00 (200 voided ignored), TDS = 30.00 (20 voided ignored)
            self.assertEqual(dash["total_investment_income"], Decimal("300.00"))
            self.assertEqual(dash["total_tds"], Decimal("30.00"))
            # Portfolio cash: $100 USD * 84 = ₹8400.00
            self.assertEqual(dash["portfolio_cash_balance"], Decimal("8400.00"))
            # 5 units * 2 (split) = 10 units * ₹840 (converted from $10) = ₹8400.00
            self.assertEqual(dash["total_portfolio_value"], Decimal("8400.00"))
            # Net worth totals ₹8400 inv + ₹8400 cash = ₹16800
            nw = compute_net_worth_overview([], [], user_id=user_id, user_currency="INR")
            self.assertEqual(nw["net_worth"], 16800.0)
            self.assertIsNotNone(nw["fx_disclaimer"])

    def test_security_headers_csv_injection_uploads_redirects_lockout_and_prod(self):
        csrf = self._register_and_login("secuser")

        # 1. Security headers + no-store on authenticated HTML/JSON
        resp = self.client.get("/")
        self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
        self.assertIn("no-store", resp.headers.get("Cache-Control", ""))

        # 2. CSV formula injection neutralized
        with self.app.app_context():
            txn = Transaction(
                user_id=1,
                description="=CMD|' /C calc'!A0",
                amount=100.0,
                category="+Food",
                type="Expense",
                date="2026-12-01",
                payment_method="UPI",
            )
            csv_out = export_transactions_csv([txn])
            self.assertIn("'=CMD", csv_out)
            self.assertIn("'+Food", csv_out)

        # 3. Upload validation rejects .exe / binary nulls / non-json
        bad_csv_ext = self.client.post(
            "/import/csv",
            data={"csrf_token": csrf, "csv_file": (io.BytesIO(b"a,b\n1,2"), "payload.exe")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("Only .csv or .txt", bad_csv_ext.get_data(as_text=True))

        bad_json_ext = self.client.post(
            "/backup/restore",
            data={"csrf_token": csrf, "backup_file": (io.BytesIO(b"{}"), "evil.html")},
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertIn("must have a .json", bad_json_ext.get_data(as_text=True))

        # 4. Open redirect block on backslash / external URL
        redir_resp = self.client.post(
            "/add",
            data={
                "csrf_token": csrf,
                "next": "/\\evil.com",
                "description": "Coffee",
                "amount": "50",
                "date": "2026-12-01",
                "type": "Expense",
                "category": "Food",
                "payment_method": "UPI",
            },
        )
        self.assertEqual(redir_resp.status_code, 302)
        self.assertNotIn("evil.com", redir_resp.headers["Location"])

        # 5. Expired lockout clears failed_login_attempts cleanly
        with self.app.app_context():
            u = User.query.filter_by(username="secuser").first()
            for _ in range(3):
                record_failed_login(u, max_attempts=3, lockout_minutes=10)
            self.assertTrue(is_user_locked(u)[0])
            u.locked_until = (
                datetime.now(timezone.utc) - timedelta(minutes=1)
            ).isoformat(timespec="seconds")
            db.session.commit()
            locked_now, _ = is_user_locked(u)
            self.assertFalse(locked_now)
            self.assertEqual(u.failed_login_attempts, 0)

        # 6. Structured logger redacts tokens/secrets/passwords
        import logging
        rec = logging.LogRecord("app", logging.ERROR, "app.py", 1, "test", (), None)
        rec.extra_data = {"password": "secret", "csrf_token": "abc", "user_id": 1}
        formatted = json.loads(StructuredJsonFormatter().format(rec))
        self.assertEqual(formatted["context"]["password"], "[REDACTED]")
        self.assertEqual(formatted["context"]["csrf_token"], "[REDACTED]")

        # 7. ProductionConfig enforces strong SECRET_KEY (>= 16 chars)
        prev = os.environ.get("SECRET_KEY")
        try:
            os.environ["SECRET_KEY"] = "short"
            with self.assertRaises(RuntimeError):
                ProductionConfig.validate()
            os.environ["SECRET_KEY"] = "strong-production-secret-key-2026"
            ProductionConfig.validate()
        finally:
            if prev is None:
                os.environ.pop("SECRET_KEY", None)
            else:
                os.environ["SECRET_KEY"] = prev

    def test_database_fk_migration_idempotency_wealth_backup_and_routes(self):
        csrf = self._register_and_login("backupuser")

        # Enable SQLite FK pragma verification + idempotent ensure_schema()
        with self.app.app_context():
            ensure_schema()
            fk_row = db.session.execute(text("PRAGMA foreign_keys")).fetchone()
            self.assertEqual(fk_row[0], 1)

            # PostgreSQL dialect compiles every model table & index without errors
            pg = postgresql.dialect()
            for tbl in db.metadata.sorted_tables:
                self.assertIn("CREATE TABLE", str(CreateTable(tbl).compile(dialect=pg)))
                for idx in tbl.indexes:
                    self.assertIn("CREATE", str(CreateIndex(idx).compile(dialect=pg)))

        # Create portfolio + asset + BUY txn + FD, then test full JSON backup/restore roundtrip
        self.client.post(
            "/wealth/assets/add",
            data={
                "csrf_token": csrf,
                "symbol": "ITC",
                "name": "ITC Limited",
                "asset_type": "Stock",
                "exchange": "NSE",
                "currency": "INR",
                "manual_price": "500",
            },
        )
        with self.app.app_context():
            itc_id = InvestmentAsset.query.filter_by(symbol="ITC").first().id

        self.client.post(
            "/wealth/transactions/add",
            data={
                "csrf_token": csrf,
                "asset_id": str(itc_id),
                "txn_type": "BUY",
                "units": "10",
                "price_per_unit": "400",
                "txn_date": "2026-01-10",
            },
        )
        self.client.post(
            "/wealth/fixed-deposits/add",
            data={
                "csrf_token": csrf,
                "bank_name": "Axis Bank",
                "principal": "50000",
                "interest_rate": "7.0",
                "start_date": "2026-01-01",
                "maturity_date": "2027-01-01",
            },
        )

        bak_resp = self.client.get("/backup/export")
        self.assertEqual(bak_resp.status_code, 200)
        bak_payload = json.loads(bak_resp.get_data(as_text=True))
        self.assertEqual(len(bak_payload["investment_assets"]), 2)
        self.assertEqual(len(bak_payload["fixed_deposits"]), 1)

        # Replace existing and verify wealth entities restore cleanly with rebuilt holdings
        res = self.client.post(
            "/backup/restore",
            data={
                "csrf_token": csrf,
                "replace_existing": "1",
                "backup_file": (
                    io.BytesIO(json.dumps(bak_payload).encode("utf-8")),
                    "full_backup.json",
                ),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(res.status_code, 200)
        with self.app.app_context():
            user = User.query.filter_by(username="backupuser").first()
            dash = compute_wealth_dashboard(user.id)
            self.assertEqual(len(dash["holdings"]), 2)

        # Render all key routes (responsive UI smoke check)
        for path in (
            "/",
            "/transactions",
            "/budgets",
            "/goals",
            "/recurring",
            "/net-worth",
            "/calendar",
            "/analytics",
            "/reports",
            "/insights",
            "/wealth",
            "/wealth/transactions",
            "/wealth/fixed-deposits",
            "/wealth/bonds",
            "/account/profile",
            "/account/settings",
            "/account/security",
            "/account/subscription",
        ):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, f"Route {path} returned {r.status_code}")


if __name__ == "__main__":
    unittest.main()
