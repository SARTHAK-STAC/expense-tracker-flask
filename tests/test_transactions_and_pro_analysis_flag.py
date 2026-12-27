from datetime import date
import os
import re
import sys
import tempfile
import unittest

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from app import create_app  # noqa: E402
from models import Transaction, User, db  # noqa: E402
from services.subscriptions import change_subscription_plan, get_user_entitlements  # noqa: E402


class TransactionsAndProAnalysisFlagTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.app = self._make_app(pro_analysis_free=True)
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        os.close(self.db_fd)
        for suf in ("", "-wal", "-shm"):
            p = self.db_path + suf
            if os.path.exists(p):
                os.remove(p)

    def _make_app(self, pro_analysis_free: bool):
        return create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "MAIL_BACKEND": "memory",
                "PRO_ANALYSIS_FREE": pro_analysis_free,
            }
        )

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

    def _register_and_login(self, username="free_analyst", password="StrongPass!123"):
        csrf = self._get_csrf(path="/signup")
        r1 = self.client.post(
            "/signup",
            data={
                "csrf_token": csrf,
                "username": username,
                "email": f"{username}@example.com",
                "password": password,
            },
            follow_redirects=True,
        )
        self.assertEqual(r1.status_code, 200)

        csrf = self._get_csrf(path="/login")
        r2 = self.client.post(
            "/login",
            data={"csrf_token": csrf, "username": username, "password": password},
            follow_redirects=True,
        )
        self.assertEqual(r2.status_code, 200)
        return self._get_csrf(path="/")

    def test_pro_analysis_accessible_when_flag_true_and_other_pro_features_stay_gated(self):
        csrf = self._register_and_login("flag_true_user")

        # 1. Pro Analysis endpoints work for authenticated Free user when PRO_ANALYSIS_FREE=True
        for route in (
            "/intelligence/forecasts",
            "/api/intelligence/forecasts",
            "/api/pro/forecasts",
            "/reports/detailed",
            "/wealth/investment-analytics",
        ):
            resp = self.client.get(route)
            self.assertEqual(resp.status_code, 200, f"Expected 200 for {route}")

        post_detailed = self.client.post(
            "/intelligence/monthly-report/detailed",
            data={"csrf_token": csrf, "month": date.today().strftime("%Y-%m")},
            follow_redirects=True,
        )
        self.assertEqual(post_detailed.status_code, 200)

        ai_summary = self.client.post(
            "/insights/ai-summary",
            data={"csrf_token": csrf},
            follow_redirects=True,
        )
        self.assertEqual(ai_summary.status_code, 200)

        # 2. Frontend hides upgrade locks for Pro Analysis while keeping subscription status honest
        insights_html = self.client.get("/insights").get_data(as_text=True)
        self.assertNotIn("AI Advisor requires Pro Plan", insights_html)

        report_html = self.client.get("/intelligence/monthly-report").get_data(as_text=True)
        self.assertNotIn("Unlock Detailed Pro Brief", report_html)
        self.assertIn("Spending Breakdown &amp; Budget Performance", report_html)

        sub_html = self.client.get("/account/subscription").get_data(as_text=True)
        self.assertIn("Current Plan: Free", sub_html)

        # 3. Other premium features remain restricted on Free plan
        self.assertEqual(self.client.get("/wealth/ai-context").status_code, 403)
        self.assertEqual(self.client.get("/api/pro/wealth-metrics").status_code, 403)

        with self.app.app_context():
            user = User.query.filter_by(username="flag_true_user").first()
            ent = get_user_entitlements(user.id, config=self.app.config)
            self.assertFalse(ent["is_pro"])
            self.assertTrue(ent["pro_analysis_free"])
            self.assertIn("pro_forecasts", ent["features"])
            self.assertNotIn("pro_wealth_ai", ent["features"])
            self.assertNotIn("pro_wealth_twr_xirr", ent["features"])

    def test_pro_analysis_restriction_restored_when_flag_false(self):
        csrf = self._register_and_login("flag_false_user")

        # Toggle flag off -> strict subscription enforcement restored immediately
        self.app.config["PRO_ANALYSIS_FREE"] = False

        for route in (
            "/intelligence/forecasts",
            "/api/intelligence/forecasts",
            "/api/pro/forecasts",
            "/reports/detailed",
            "/wealth/investment-analytics",
        ):
            self.assertEqual(self.client.get(route).status_code, 403)

        self.assertEqual(
            self.client.post(
                "/intelligence/monthly-report/detailed",
                data={"csrf_token": csrf},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(
                "/insights/ai-summary",
                data={"csrf_token": csrf},
            ).status_code,
            403,
        )

        # Upgrade prompt returns in UI
        insights_html = self.client.get("/insights").get_data(as_text=True)
        self.assertIn("AI Advisor requires Pro Plan", insights_html)

        report_html = self.client.get("/intelligence/monthly-report").get_data(as_text=True)
        self.assertIn("Unlock Detailed Pro Brief", report_html)

        # Grant Pro subscription -> Pro Analysis works again even with flag false
        with self.app.app_context():
            user = User.query.filter_by(username="flag_false_user").first()
            change_subscription_plan(user.id, "pro", provider="manual", duration_days=30)

        self.assertEqual(self.client.get("/intelligence/forecasts").status_code, 200)
        self.assertEqual(self.client.get("/wealth/investment-analytics").status_code, 200)
        self.assertEqual(self.client.get("/wealth/ai-context").status_code, 200)

    def test_unauthenticated_users_remain_blocked_even_when_pro_analysis_free(self):
        # Flag is True in setUp, yet unauthenticated clients stay blocked
        for html_route in (
            "/intelligence/forecasts",
            "/reports/detailed",
            "/wealth/investment-analytics",
        ):
            resp = self.client.get(html_route, follow_redirects=False)
            self.assertEqual(resp.status_code, 302)
            self.assertIn("/login", resp.headers.get("Location", ""))

        for api_route in (
            "/api/intelligence/forecasts",
            "/api/pro/forecasts",
        ):
            self.assertEqual(self.client.get(api_route).status_code, 401)

    def test_transactions_ui_form_pagination_and_responsive_css(self):
        csrf = self._register_and_login("txn_ui_user")
        today_str = date.today().strftime("%Y-%m-%d")

        # Create 55 transactions to verify both form submission and pagination UI
        with self.app.app_context():
            user = User.query.filter_by(username="txn_ui_user").first()
            for idx in range(54):
                db.session.add(
                    Transaction(
                        user_id=user.id,
                        description=f"Ledger Entry {idx:02d}",
                        amount=100.0 + idx,
                        category="Food",
                        type="Expense",
                        date=today_str,
                        payment_method="UPI",
                    )
                )
            db.session.commit()

        add_resp = self.client.post(
            "/add",
            data={
                "csrf_token": csrf,
                "next": "/transactions",
                "description": "Swiggy Quick Lunch",
                "amount": "325.50",
                "date": today_str,
                "type": "Expense",
                "category": "Auto",
                "payment_method": "UPI",
            },
            follow_redirects=True,
        )
        self.assertEqual(add_resp.status_code, 200)
        page1_html = add_resp.get_data(as_text=True)

        # Transactions UI improvements rendered cleanly
        self.assertIn("grid-transactions-top", page1_html)
        self.assertIn("txn-form-grid", page1_html)
        self.assertIn("txn-filter-grid", page1_html)
        self.assertIn("data-smart-trigger", page1_html)
        self.assertIn("Auto-Categorize", page1_html)
        self.assertIn("Swiggy Quick Lunch", page1_html)
        self.assertIn("Page 1 of 2", page1_html)

        page2_html = self.client.get("/transactions?page=2").get_data(as_text=True)
        self.assertIn("Page 2 of 2", page2_html)

        # Verify responsive layout & button design system rules exist in style.css
        css_path = os.path.join(PROJECT_DIR, "static", "style.css")
        with open(css_path, "r", encoding="utf-8") as handle:
            css = handle.read()
        self.assertIn("overflow-x: hidden;", css)
        self.assertIn(".btn-tertiary", css)
        self.assertIn(".txn-form-grid", css)
        self.assertIn("@media (max-width: 1120px)", css)
        self.assertIn("@media (max-width: 680px)", css)
        self.assertIn("@media (max-width: 400px)", css)


if __name__ == "__main__":
    unittest.main()
