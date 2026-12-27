import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, timedelta

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from app import create_app  # noqa: E402
from models import (  # noqa: E402
    Budget,
    Category,
    Goal,
    NetWorthAccount,
    NetWorthSnapshot,
    RecurringPayment,
    Transaction,
    User,
    db,
    ensure_schema,
)


class ExpenseTrackerTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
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

    def _get_csrf(self, path="/login"):
        resp = self.client.get(path)
        self.assertIn(resp.status_code, (200, 302))
        match = re.search(
            r'name="csrf_token"\s+value="([^"]+)"', resp.get_data(as_text=True)
        )
        if match:
            return match.group(1)
        with self.client.session_transaction() as sess:
            return sess.get("_csrf_token", "")

    def _signup_and_login(self, username="alice", password="secret123"):
        csrf = self._get_csrf("/signup")
        r1 = self.client.post(
            "/signup",
            data={"csrf_token": csrf, "username": username, "password": password},
            follow_redirects=True,
        )
        self.assertEqual(r1.status_code, 200)

        csrf = self._get_csrf("/login")
        r2 = self.client.post(
            "/login",
            data={"csrf_token": csrf, "username": username, "password": password},
            follow_redirects=True,
        )
        self.assertEqual(r2.status_code, 200)
        return self._get_csrf("/")

    def test_auth_hashing_and_legacy_upgrade(self):
        self._signup_and_login("alice", "pass1234")
        with self.app.app_context():
            user = User.query.filter_by(username="alice").first()
            self.assertIsNotNone(user)
            self.assertNotEqual(user.password, "pass1234")
            self.assertTrue(user.password.startswith(("pbkdf2:", "scrypt:")))

            # Simulate legacy plaintext account
            legacy = User(username="legacy_user", password="oldpassword")
            db.session.add(legacy)
            db.session.commit()

        csrf = self._get_csrf("/")
        self.client.post("/logout", data={"csrf_token": csrf})

        csrf = self._get_csrf("/login")
        resp = self.client.post(
            "/login",
            data={"csrf_token": csrf, "username": "legacy_user", "password": "oldpassword"},
            follow_redirects=True,
        )
        self.assertEqual(resp.status_code, 200)
        with self.app.app_context():
            upgraded = User.query.filter_by(username="legacy_user").first()
            self.assertTrue(upgraded.password.startswith(("pbkdf2:", "scrypt:")))

    def test_csrf_and_idor_protection(self):
        csrf_a = self._signup_and_login("alice", "pass1234")
        today_str = date.today().strftime("%Y-%m-%d")

        # Missing CSRF rejected
        bad = self.client.post(
            "/add",
            data={
                "description": "Hack",
                "amount": "100",
                "date": today_str,
                "type": "Expense",
                "category": "Food",
                "payment_method": "UPI",
            },
        )
        self.assertEqual(bad.status_code, 403)

        # Alice creates a transaction
        ok = self.client.post(
            "/add",
            data={
                "csrf_token": csrf_a,
                "description": "Alice Coffee",
                "amount": "250",
                "date": today_str,
                "type": "Expense",
                "category": "Food",
                "payment_method": "UPI",
            },
            follow_redirects=True,
        )
        self.assertEqual(ok.status_code, 200)

        with self.app.app_context():
            txn_id = Transaction.query.first().id

        # Logout Alice, login Bob
        self.client.post("/logout", data={"csrf_token": csrf_a})
        csrf_b = self._signup_and_login("bob", "pass1234")

        # Bob cannot view/update/delete Alice's transaction
        self.assertEqual(self.client.get(f"/edit/{txn_id}").status_code, 404)
        self.assertEqual(
            self.client.post(
                f"/update/{txn_id}",
                data={
                    "csrf_token": csrf_b,
                    "description": "Stolen",
                    "amount": "1",
                    "date": today_str,
                    "type": "Expense",
                    "category": "Food",
                },
            ).status_code,
            404,
        )
        self.assertEqual(
            self.client.post(
                f"/delete/{txn_id}", data={"csrf_token": csrf_b}
            ).status_code,
            404,
        )

        # Bob clearing his data leaves Alice's data untouched
        self.client.post("/clear", data={"csrf_token": csrf_b})
        with self.app.app_context():
            self.assertEqual(Transaction.query.count(), 1)

    def test_transactions_crud_filter_sort_and_smart_categorize(self):
        csrf = self._signup_and_login("alice", "pass1234")
        today_str = date.today().strftime("%Y-%m-%d")
        yesterday_str = (date.today() - timedelta(days=1)).strftime("%Y-%m-%d")

        # Auto-categorization on /add
        self.client.post(
            "/add",
            data={
                "csrf_token": csrf,
                "description": "Swiggy biryani order",
                "amount": "450",
                "date": today_str,
                "type": "Expense",
                "category": "Auto",
                "payment_method": "UPI",
            },
        )
        self.client.post(
            "/add",
            data={
                "csrf_token": csrf,
                "description": "Monthly Salary",
                "amount": "50000",
                "date": yesterday_str,
                "type": "Income",
                "category": "Auto",
                "payment_method": "Bank Transfer",
            },
        )

        with self.app.app_context():
            txns = Transaction.query.order_by(Transaction.id.asc()).all()
            self.assertEqual(len(txns), 2)
            self.assertEqual(txns[0].category, "Food")
            self.assertEqual(txns[1].category, "Salary")
            food_id = txns[0].id

        # API suggest-category
        api_resp = self.client.get(
            "/api/suggest-category?description=Uber%20airport%20ride&type=Expense"
        )
        self.assertEqual(api_resp.status_code, 200)
        self.assertEqual(api_resp.get_json()["category"], "Travel")

        # Custom category
        self.client.post(
            "/categories/add",
            data={
                "csrf_token": csrf,
                "name": "Subscriptions",
                "kind": "Expense",
                "color": "#ec4899",
            },
        )

        # Update transaction
        upd = self.client.post(
            f"/update/{food_id}",
            data={
                "csrf_token": csrf,
                "description": "Swiggy Family Dinner",
                "amount": "900",
                "date": today_str,
                "type": "Expense",
                "category": "Food",
                "payment_method": "Credit Card",
            },
            follow_redirects=True,
        )
        self.assertEqual(upd.status_code, 200)
        self.assertIn("Swiggy Family Dinner", upd.get_data(as_text=True))

        # Filter & sort on /transactions
        filt = self.client.get("/transactions?category=Food&sort_by=amount&sort_dir=asc")
        body = filt.get_data(as_text=True)
        self.assertIn("Swiggy Family Dinner", body)
        self.assertNotIn("Monthly Salary", body)

        # Delete transaction
        self.client.post(f"/delete/{food_id}", data={"csrf_token": csrf})
        with self.app.app_context():
            self.assertEqual(Transaction.query.count(), 1)

    def test_budgets_analytics_goals_and_insights(self):
        csrf = self._signup_and_login("alice", "pass1234")
        cur_month = date.today().strftime("%Y-%m")
        today_str = date.today().strftime("%Y-%m-%d")

        # Add transactions
        for desc, amt, cat, ttype in [
            ("Salary", "60000", "Salary", "Income"),
            ("Lunch", "300", "Food", "Expense"),
            ("Groceries", "2200", "Food", "Expense"),
            ("Dinner", "2800", "Food", "Expense"),
            ("Flight", "9500", "Travel", "Expense"),
        ]:
            self.client.post(
                "/add",
                data={
                    "csrf_token": csrf,
                    "description": desc,
                    "amount": amt,
                    "date": today_str,
                    "type": ttype,
                    "category": cat,
                    "payment_method": "UPI",
                },
            )

        # Set budget lower than spend -> triggers exceeded alert
        self.client.post(
            "/budgets/save",
            data={
                "csrf_token": csrf,
                "month": cur_month,
                "category": "Food",
                "limit_amount": "4000",
            },
        )
        b_resp = self.client.get(f"/budgets?month={cur_month}")
        self.assertEqual(b_resp.status_code, 200)
        self.assertIn("exceeded budget", b_resp.get_data(as_text=True))

        # Analytics page across presets
        for preset in ("7d", "30d", "90d", "ytd", "all"):
            a_resp = self.client.get(f"/analytics?preset={preset}")
            self.assertEqual(a_resp.status_code, 200)

        # Financial Goals
        self.client.post(
            "/goals/add",
            data={
                "csrf_token": csrf,
                "title": "Emergency Fund",
                "target_amount": "10000",
                "saved_amount": "2500",
                "target_date": (date.today() + timedelta(days=90)).strftime("%Y-%m-%d"),
            },
        )
        with self.app.app_context():
            goal_id = Goal.query.first().id

        self.client.post(
            f"/goals/contribute/{goal_id}",
            data={"csrf_token": csrf, "amount": "2500", "action": "add"},
        )
        g_resp = self.client.get("/goals")
        self.assertIn("50.0%", g_resp.get_data(as_text=True))

        # Dashboard, Insights, Monthly Report
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/insights").status_code, 200)
        rep = self.client.get(f"/report/monthly?month={cur_month}")
        self.assertEqual(rep.status_code, 200)
        self.assertIn("FinPulse Monthly Statement", rep.get_data(as_text=True))

    def test_csv_import_export_and_json_backup_restore(self):
        csrf = self._signup_and_login("alice", "pass1234")

        # Atomic validation: any invalid row rejects entire CSV commit
        bad_csv = (
            "date,description,amount,type,category,payment_method\n"
            "2026-12-01,Metro Card,300,Expense,Travel,UPI\n"
            "bad-date,Broken Row,100,Expense,Food,Cash\n"
        ).encode("utf-8")

        bad_imp = self.client.post(
            "/import/csv",
            data={
                "csrf_token": csrf,
                "csv_file": (io.BytesIO(bad_csv), "bad.csv"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(bad_imp.status_code, 200)
        self.assertIn("0 rows committed", bad_imp.get_data(as_text=True))
        with self.app.app_context():
            self.assertEqual(Transaction.query.count(), 0)

        # Clean CSV commits all rows
        valid_csv = (
            "date,description,amount,type,category,payment_method\n"
            "2026-12-01,Metro Card,300,Expense,Travel,UPI\n"
            "2026-12-02,Client Invoice,15000,Income,,Bank Transfer\n"
        ).encode("utf-8")

        imp = self.client.post(
            "/import/csv",
            data={
                "csrf_token": csrf,
                "csv_file": (io.BytesIO(valid_csv), "sample.csv"),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(imp.status_code, 200)
        with self.app.app_context():
            self.assertEqual(Transaction.query.count(), 2)

        exp = self.client.get("/export/csv")
        self.assertEqual(exp.status_code, 200)
        self.assertIn("Metro Card", exp.get_data(as_text=True))

        bak = self.client.get("/backup/export")
        self.assertEqual(bak.status_code, 200)
        bak_json = json.loads(bak.get_data(as_text=True))
        self.assertEqual(len(bak_json["transactions"]), 2)
        self.assertEqual(bak_json["version"], 3)

        # Clear and restore
        self.client.post("/clear", data={"csrf_token": csrf})
        with self.app.app_context():
            self.assertEqual(Transaction.query.count(), 0)

        res = self.client.post(
            "/backup/restore",
            data={
                "csrf_token": csrf,
                "replace_existing": "1",
                "backup_file": (
                    io.BytesIO(json.dumps(bak_json).encode("utf-8")),
                    "backup.json",
                ),
            },
            content_type="multipart/form-data",
            follow_redirects=True,
        )
        self.assertEqual(res.status_code, 200)
        with self.app.app_context():
            self.assertEqual(Transaction.query.count(), 2)

    def test_recurring_payments_and_no_duplicate_transactions(self):
        csrf_a = self._signup_and_login("alice", "pass1234")
        due_soon = (date.today() + timedelta(days=2)).strftime("%Y-%m-%d")

        # Add monthly subscription + weekly income
        self.client.post(
            "/recurring/add",
            data={
                "csrf_token": csrf_a,
                "title": "Netflix Plan",
                "amount": "649",
                "category": "Entertainment",
                "type": "Expense",
                "payment_method": "Credit Card",
                "frequency": "monthly",
                "next_due_date": due_soon,
                "is_subscription": "1",
            },
        )
        self.client.post(
            "/recurring/add",
            data={
                "csrf_token": csrf_a,
                "title": "Weekly Retainer",
                "amount": "2000",
                "category": "Freelance",
                "type": "Income",
                "payment_method": "Bank Transfer",
                "frequency": "weekly",
                "next_due_date": due_soon,
            },
        )

        rec_page = self.client.get("/recurring")
        self.assertEqual(rec_page.status_code, 200)
        body = rec_page.get_data(as_text=True)
        self.assertIn("Netflix Plan", body)
        self.assertIn("due in 2 day(s)", body)
        # 649 * 12 = 7,788.00 annual expense
        self.assertIn("7,788.00", body)

        with self.app.app_context():
            netflix = RecurringPayment.query.filter_by(title="Netflix Plan").first()
            rec_id = netflix.id

        # Mark paid WITHOUT logging transaction -> advances due date, 0 transactions
        self.client.post(f"/recurring/pay/{rec_id}", data={"csrf_token": csrf_a})
        with self.app.app_context():
            self.assertEqual(Transaction.query.count(), 0)
            updated = db.session.get(RecurringPayment, rec_id)
            self.assertNotEqual(updated.next_due_date, due_soon)

        # Mark paid WITH log_transaction twice on same day -> creates only 1 transaction (no duplicate)
        self.client.post(
            f"/recurring/pay/{rec_id}",
            data={"csrf_token": csrf_a, "log_transaction": "1"},
        )
        self.client.post(
            f"/recurring/pay/{rec_id}",
            data={"csrf_token": csrf_a, "log_transaction": "1"},
        )
        with self.app.app_context():
            self.assertEqual(Transaction.query.count(), 1)

        # Toggle & IDOR isolation against Bob
        self.client.post(f"/recurring/toggle/{rec_id}", data={"csrf_token": csrf_a})
        self.client.post("/logout", data={"csrf_token": csrf_a})
        csrf_b = self._signup_and_login("bob", "pass1234")
        self.assertEqual(
            self.client.post(
                f"/recurring/delete/{rec_id}", data={"csrf_token": csrf_b}
            ).status_code,
            404,
        )

    def test_net_worth_separation_and_snapshots(self):
        csrf = self._signup_and_login("alice", "pass1234")

        # Add a ledger transaction to ensure it stays separate from manual net worth
        self.client.post(
            "/add",
            data={
                "csrf_token": csrf,
                "description": "Bonus",
                "amount": "9999",
                "date": date.today().strftime("%Y-%m-%d"),
                "type": "Income",
                "category": "Salary",
                "payment_method": "Bank Transfer",
            },
        )

        self.client.post(
            "/net-worth/add",
            data={
                "csrf_token": csrf,
                "name": "HDFC Savings",
                "bucket": "Bank Balance",
                "balance": "120000",
                "notes": "Primary bank",
            },
        )
        self.client.post(
            "/net-worth/add",
            data={
                "csrf_token": csrf,
                "name": "Index Fund",
                "bucket": "Investments",
                "balance": "80000",
            },
        )
        self.client.post(
            "/net-worth/add",
            data={
                "csrf_token": csrf,
                "name": "Car Loan",
                "bucket": "Loans",
                "balance": "50000",
            },
        )

        nw_resp = self.client.get("/net-worth")
        self.assertEqual(nw_resp.status_code, 200)
        body = nw_resp.get_data(as_text=True)
        # Net Worth = (120000 + 80000) - 50000 = 150,000.00 (completely independent of 9999 ledger txn)
        self.assertIn("150,000.00", body)
        self.assertIn("200,000.00", body)
        self.assertIn("50,000.00", body)

        with self.app.app_context():
            acc = NetWorthAccount.query.filter_by(name="HDFC Savings").first()
            acc_id = acc.id
            snap = NetWorthSnapshot.query.first()
            self.assertEqual(snap.net_worth, 150000.0)

        self.client.post(
            f"/net-worth/update/{acc_id}",
            data={"csrf_token": csrf, "balance": "140000"},
        )
        with self.app.app_context():
            snap = NetWorthSnapshot.query.first()
            self.assertEqual(snap.net_worth, 170000.0)

    def test_financial_calendar_advanced_reports_and_intelligence(self):
        csrf = self._signup_and_login("alice", "pass1234")
        cur_month = date.today().strftime("%Y-%m")
        today_str = date.today().strftime("%Y-%m-%d")

        # Add recurring historical expenses across 2 months for detection & forecasting
        prev_month_dt = date.today().replace(day=1) - timedelta(days=15)
        prev_str = prev_month_dt.strftime("%Y-%m-%d")

        for desc, amt, dt, ttype, cat in [
            ("Salary", "50000", today_str, "Income", "Salary"),
            ("Broadband Bill", "999", prev_str, "Expense", "Bills"),
            ("Broadband Bill", "999", today_str, "Expense", "Bills"),
            ("Groceries", "2500", today_str, "Expense", "Food"),
        ]:
            self.client.post(
                "/add",
                data={
                    "csrf_token": csrf,
                    "description": desc,
                    "amount": amt,
                    "date": dt,
                    "type": ttype,
                    "category": cat,
                    "payment_method": "UPI",
                },
            )

        self.client.post(
            "/budgets/save",
            data={
                "csrf_token": csrf,
                "month": cur_month,
                "category": "Food",
                "limit_amount": "5000",
            },
        )
        self.client.post(
            "/goals/add",
            data={
                "csrf_token": csrf,
                "title": "Laptop Upgrade",
                "target_amount": "60000",
                "saved_amount": "15000",
                "target_date": f"{cur_month}-28",
            },
        )
        self.client.post(
            "/recurring/add",
            data={
                "csrf_token": csrf,
                "title": "Cloud Backup",
                "amount": "199",
                "category": "Bills",
                "type": "Expense",
                "payment_method": "UPI",
                "frequency": "monthly",
                "next_due_date": today_str,
            },
        )

        # Calendar page shows transactions, bills, budget cycle, and goal deadline
        cal_resp = self.client.get(f"/calendar?month={cur_month}")
        self.assertEqual(cal_resp.status_code, 200)
        cal_body = cal_resp.get_data(as_text=True)
        self.assertIn("Broadband Bill", cal_body)
        self.assertIn("Cloud Backup", cal_body)
        self.assertIn("Laptop Upgrade", cal_body)
        self.assertIn("Budget cycle close", cal_body)

        # Advanced Reports & CSV export
        rep_resp = self.client.get("/reports")
        self.assertEqual(rep_resp.status_code, 200)
        self.assertIn("Annual Summaries", rep_resp.get_data(as_text=True))

        csv_rep = self.client.get("/reports/export/csv")
        self.assertEqual(csv_rep.status_code, 200)
        self.assertIn("Category", csv_rep.get_data(as_text=True))

        # Smart Insights scores, predictions, and recurring detection
        ins_resp = self.client.get("/insights")
        self.assertEqual(ins_resp.status_code, 200)
        ins_body = ins_resp.get_data(as_text=True)
        self.assertIn("Monthly Financial Health Score", ins_body)
        self.assertIn("Spending Discipline Score", ins_body)
        self.assertIn("Savings Performance Score", ins_body)
        self.assertIn("Broadband Bill", ins_body)
        self.assertIn("Next Month Forecast", ins_body)

    def test_legacy_sqlite_migration_adds_payment_method(self):
        fd, legacy_db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        try:
            conn = sqlite3.connect(legacy_db)
            conn.execute(
                "CREATE TABLE user (id INTEGER PRIMARY KEY, username VARCHAR(50) UNIQUE NOT NULL, password VARCHAR(200) NOT NULL)"
            )
            conn.execute(
                'CREATE TABLE "transaction" (id INTEGER PRIMARY KEY, user_id INTEGER, description VARCHAR(100), amount FLOAT, category VARCHAR(50), type VARCHAR(20), date VARCHAR(20))'
            )
            conn.execute(
                'INSERT INTO "transaction" (id, user_id, description, amount, category, type, date) VALUES (1, 1, "Tea", 20.0, "Food", "Expense", "2026-12-01")'
            )
            conn.commit()
            conn.close()

            legacy_app = create_app(
                {
                    "TESTING": True,
                    "SQLALCHEMY_DATABASE_URI": f"sqlite:///{legacy_db}",
                }
            )
            with legacy_app.app_context():
                txn = db.session.get(Transaction, 1)
                self.assertEqual(txn.description, "Tea")
                self.assertEqual(txn.payment_method, "Other")
                db.session.remove()
                db.engine.dispose()
        finally:
            if os.path.exists(legacy_db):
                os.remove(legacy_db)

    def test_pro_analysis_free_environment_defaults_and_entitlements(self):
        from unittest.mock import patch
        import config as app_config
        from services.subscriptions import is_pro_analysis_free

        # Static class checks: Testing & Production default False; Base/Development keep reversible default
        self.assertIn("PRO_ANALYSIS_FREE", app_config.ProductionConfig.__dict__)
        self.assertFalse(app_config.TestingConfig.PRO_ANALYSIS_FREE)
        self.assertTrue(app_config.BaseConfig.PRO_ANALYSIS_FREE)
        self.assertTrue(app_config.DevelopmentConfig.PRO_ANALYSIS_FREE)

        def _create_isolated_app(env_name: str, env_updates: dict, test_cfg: dict | None = None):
            fd, db_path = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            env_copy = {k: v for k, v in os.environ.items() if k != "PRO_ANALYSIS_FREE"}
            env_copy["DATABASE_URL"] = f"sqlite:///{db_path}"
            env_copy["SECRET_KEY"] = "audit-test-secret-key-at-least-32-chars"
            env_copy.update(env_updates)
            merged_cfg = dict(test_cfg or {})
            if env_name != "production" and "SQLALCHEMY_DATABASE_URI" not in merged_cfg:
                merged_cfg["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{db_path}"
            with patch.dict(os.environ, env_copy, clear=True):
                created = create_app(test_config=merged_cfg or None, env_name=env_name)
            return created, db_path

        def _cleanup_isolated_app(app_obj, db_path: str):
            try:
                if app_obj is not None:
                    with app_obj.app_context():
                        db.session.remove()
                        db.engine.dispose()
            finally:
                for p in (db_path, f"{db_path}-wal", f"{db_path}-shm"):
                    if os.path.exists(p):
                        os.remove(p)

        def _signup_client(app_obj, username: str):
            c = app_obj.test_client()
            resp = c.get("/signup", base_url="https://localhost")
            m = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp.get_data(as_text=True))
            csrf = m.group(1)
            c.post(
                "/signup",
                data={"csrf_token": csrf, "username": username, "password": "secret123"},
                base_url="https://localhost",
                follow_redirects=True,
            )
            resp2 = c.get("/login", base_url="https://localhost")
            m2 = re.search(r'name="csrf_token"\s+value="([^"]+)"', resp2.get_data(as_text=True))
            c.post(
                "/login",
                data={"csrf_token": m2.group(1), "username": username, "password": "secret123"},
                base_url="https://localhost",
                follow_redirects=True,
            )
            return c

        # 1. Production with missing PRO_ANALYSIS_FREE fails closed (False) & gates Free users
        prod_default_app = None
        prod_default_db = ""
        try:
            prod_default_app, prod_default_db = _create_isolated_app("production", {})
            self.assertFalse(prod_default_app.config["PRO_ANALYSIS_FREE"])
            self.assertFalse(is_pro_analysis_free(prod_default_app.config))
            c = _signup_client(prod_default_app, "prod_free_user")
            self.assertEqual(
                c.get("/api/pro/forecasts", base_url="https://localhost").status_code, 403
            )
            self.assertEqual(
                c.get("/api/pro/wealth-metrics", base_url="https://localhost").status_code, 403
            )
        finally:
            _cleanup_isolated_app(prod_default_app, prod_default_db)

        # 2. Production with explicit PRO_ANALYSIS_FREE=true unlocks Pro Analysis only
        prod_true_app = None
        prod_true_db = ""
        try:
            prod_true_app, prod_true_db = _create_isolated_app(
                "production", {"PRO_ANALYSIS_FREE": "true"}
            )
            self.assertTrue(prod_true_app.config["PRO_ANALYSIS_FREE"])
            self.assertTrue(is_pro_analysis_free(prod_true_app.config))
            c = _signup_client(prod_true_app, "prod_promo_user")
            self.assertEqual(
                c.get("/api/pro/forecasts", base_url="https://localhost").status_code, 200
            )
            # Non-Pro-Analysis paid entitlement remains gated
            self.assertEqual(
                c.get("/api/pro/wealth-metrics", base_url="https://localhost").status_code, 403
            )
        finally:
            _cleanup_isolated_app(prod_true_app, prod_true_db)

        # 3. Production with explicit PRO_ANALYSIS_FREE=false keeps it disabled
        prod_false_app = None
        prod_false_db = ""
        try:
            prod_false_app, prod_false_db = _create_isolated_app(
                "production", {"PRO_ANALYSIS_FREE": "false"}
            )
            self.assertFalse(prod_false_app.config["PRO_ANALYSIS_FREE"])
            self.assertFalse(is_pro_analysis_free(prod_false_app.config))
        finally:
            _cleanup_isolated_app(prod_false_app, prod_false_db)

        # 4. Testing default stays False, Development default stays True, explicit test_config wins
        test_default_app = None
        test_default_db = ""
        test_override_app = None
        test_override_db = ""
        dev_app = None
        dev_db = ""
        try:
            test_default_app, test_default_db = _create_isolated_app("testing", {})
            self.assertFalse(test_default_app.config["PRO_ANALYSIS_FREE"])

            test_override_app, test_override_db = _create_isolated_app(
                "testing", {"TESTING": "1"}, test_cfg={"TESTING": True, "PRO_ANALYSIS_FREE": True}
            )
            self.assertTrue(test_override_app.config["PRO_ANALYSIS_FREE"])

            dev_app, dev_db = _create_isolated_app("development", {})
            self.assertTrue(dev_app.config["PRO_ANALYSIS_FREE"])
        finally:
            _cleanup_isolated_app(test_default_app, test_default_db)
            _cleanup_isolated_app(test_override_app, test_override_db)
            _cleanup_isolated_app(dev_app, dev_db)


if __name__ == "__main__":
    unittest.main()
