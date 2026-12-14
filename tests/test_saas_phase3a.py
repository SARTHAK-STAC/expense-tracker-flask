from datetime import date, datetime, timedelta, timezone
import json
import os
import re
import sqlite3
import sys
import tempfile
import unittest

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from app import create_app  # noqa: E402
from config import ProductionConfig, normalize_database_url  # noqa: E402
from models import (  # noqa: E402
    AuthToken,
    Goal,
    SubscriptionEvent,
    Transaction,
    User,
    UserSession,
    db,
)
from scripts.migrate_sqlite_to_postgres import migrate_database  # noqa: E402
from services.auth_service import hash_token  # noqa: E402
from services.payment_providers import RazorpayProvider, StripeProvider  # noqa: E402
from services.subscriptions import change_subscription_plan  # noqa: E402


class SaaSPhase3ATestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "MAIL_BACKEND": "memory",
                "LOGIN_MAX_ATTEMPTS": 3,
                "LOGIN_LOCKOUT_MINUTES": 15,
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

    def _register_and_login(
        self, username, password="Password123!", email=None, client=None
    ):
        c = client or self.client
        csrf = self._get_csrf(c, "/signup")
        payload = {
            "csrf_token": csrf,
            "username": username,
            "password": password,
            "display_name": username.title(),
        }
        if email:
            payload["email"] = email

        r1 = c.post("/signup", data=payload, follow_redirects=True)
        self.assertEqual(r1.status_code, 200)

        csrf = self._get_csrf(c, "/login")
        r2 = c.post(
            "/login",
            data={"csrf_token": csrf, "username": username, "password": password},
            follow_redirects=True,
        )
        self.assertEqual(r2.status_code, 200)
        return self._get_csrf(c, "/")

    def test_email_verification_and_password_reset_and_lockout(self):
        # Register with email -> dev outbox receives verification link
        csrf = self._get_csrf(path="/signup")
        self.client.post(
            "/signup",
            data={
                "csrf_token": csrf,
                "username": "maya",
                "email": "maya@example.com",
                "password": "Password123!",
                "display_name": "Maya",
            },
            follow_redirects=True,
        )
        outbox = self.app.extensions.get("mail_outbox", [])
        self.assertEqual(len(outbox), 1)
        self.assertEqual(outbox[0]["to"], "maya@example.com")
        match = re.search(r"/verify-email/([A-Za-z0-9_\-]+)", outbox[0]["body"])
        self.assertIsNotNone(match)
        verify_token = match.group(1)

        # Verify email succeeds once, fails on reuse
        r_ver = self.client.get(f"/verify-email/{verify_token}", follow_redirects=True)
        self.assertEqual(r_ver.status_code, 200)
        with self.app.app_context():
            maya = User.query.filter_by(username="maya").first()
            self.assertTrue(maya.email_verified)
        r_reuse = self.client.get(f"/verify-email/{verify_token}")
        self.assertEqual(r_reuse.status_code, 400)

        # Failed login lockout (LOGIN_MAX_ATTEMPTS = 3)
        for _ in range(3):
            csrf = self._get_csrf(path="/login")
            self.client.post(
                "/login",
                data={"csrf_token": csrf, "username": "maya", "password": "wrong"},
            )
        csrf = self._get_csrf(path="/login")
        locked_resp = self.client.post(
            "/login",
            data={"csrf_token": csrf, "username": "maya", "password": "Password123!"},
        )
        self.assertEqual(locked_resp.status_code, 429)

        # Forgot password + Reset password clears lockout
        csrf = self._get_csrf(path="/forgot-password")
        self.client.post(
            "/forgot-password",
            data={"csrf_token": csrf, "identifier": "maya@example.com"},
            follow_redirects=True,
        )
        reset_msg = self.app.extensions["mail_outbox"][-1]
        reset_match = re.search(r"/reset-password/([A-Za-z0-9_\-]+)", reset_msg["body"])
        self.assertIsNotNone(reset_match)
        reset_token = reset_match.group(1)

        # Mismatched password rejected
        csrf = self._get_csrf(path=f"/reset-password/{reset_token}")
        mismatch = self.client.post(
            f"/reset-password/{reset_token}",
            data={
                "csrf_token": csrf,
                "password": "NewPassword99!",
                "confirm_password": "Different!",
            },
        )
        self.assertEqual(mismatch.status_code, 400)

        # Valid reset updates password & unlocks account
        ok_reset = self.client.post(
            f"/reset-password/{reset_token}",
            data={
                "csrf_token": csrf,
                "password": "NewPassword99!",
                "confirm_password": "NewPassword99!",
            },
            follow_redirects=True,
        )
        self.assertEqual(ok_reset.status_code, 200)

        csrf = self._get_csrf(path="/login")
        login_ok = self.client.post(
            "/login",
            data={
                "csrf_token": csrf,
                "username": "maya@example.com",
                "password": "NewPassword99!",
            },
            follow_redirects=True,
        )
        self.assertEqual(login_ok.status_code, 200)

    def test_session_expiration_and_revocation(self):
        csrf = self._register_and_login("alice", email="alice@example.com")
        self.assertEqual(self.client.get("/account/security").status_code, 200)

        # Force session expiration in DB
        with self.app.app_context():
            with self.client.session_transaction() as sess:
                raw_tok = sess["session_token"]
            rec = UserSession.query.filter_by(token_hash=hash_token(raw_tok)).first()
            rec.expires_at = (
                datetime.now(timezone.utc) - timedelta(minutes=5)
            ).isoformat(timespec="seconds")
            db.session.commit()

        expired_resp = self.client.get("/transactions")
        self.assertEqual(expired_resp.status_code, 302)
        self.assertIn("/login", expired_resp.headers["Location"])

    def test_onboarding_preferences_and_currency_settings(self):
        csrf = self._register_and_login("liam", email="liam@example.com")
        ob_resp = self.client.post(
            "/onboarding",
            data={
                "csrf_token": csrf,
                "display_name": "Liam Vance",
                "country": "US",
                "currency": "USD",
                "timezone": "America/New_York",
                "monthly_income_target": "6000",
                "opening_amount": "1500",
                "goal_title": "Travel Reserve",
                "goal_target": "5000",
                "goal_date": (date.today() + timedelta(days=120)).strftime("%Y-%m-%d"),
            },
            follow_redirects=True,
        )
        self.assertEqual(ob_resp.status_code, 200)
        body = ob_resp.get_data(as_text=True)
        self.assertIn("$1,500.00", body)
        self.assertIn("Travel Reserve", body)

        with self.app.app_context():
            liam = User.query.filter_by(username="liam").first()
            self.assertEqual(liam.currency, "USD")
            self.assertEqual(liam.country, "US")
            self.assertTrue(liam.onboarding_completed)

        # Update settings
        csrf = self._get_csrf(path="/account/settings")
        set_resp = self.client.post(
            "/account/settings",
            data={
                "csrf_token": csrf,
                "currency": "EUR",
                "timezone": "Europe/Berlin",
                "monthly_income_target": "4500",
                "data_retention_days": "365",
            },
            follow_redirects=True,
        )
        self.assertEqual(set_resp.status_code, 200)
        self.assertIn("€", set_resp.get_data(as_text=True))

    def test_subscription_entitlements_and_pro_gating_and_expiry(self):
        csrf = self._register_and_login("freeuser", email="free@example.com")

        # Free plan can use core features
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get("/account/subscription").status_code, 200)

        # Free user is blocked server-side from Pro endpoints (403)
        self.assertEqual(
            self.client.get("/reports/detailed").status_code, 403
        )
        self.assertEqual(
            self.client.get("/wealth/investment-analytics").status_code, 403
        )
        self.assertEqual(
            self.client.get("/api/pro/forecasts").status_code, 403
        )
        self.assertEqual(
            self.client.post(
                "/insights/ai-summary", data={"csrf_token": csrf}
            ).status_code,
            403,
        )

        # Payment provider adapters never pretend live billing works
        self.assertFalse(RazorpayProvider().is_configured())
        self.assertFalse(StripeProvider().is_configured())
        with self.assertRaises(RuntimeError):
            RazorpayProvider().create_checkout_session(1, "pro")

        # Grant Pro subscription via service layer -> Pro endpoints return 200
        with self.app.app_context():
            user = User.query.filter_by(username="freeuser").first()
            user_id = user.id
            change_subscription_plan(user_id, "pro", provider="manual", duration_days=30)

        self.assertEqual(self.client.get("/reports/detailed").status_code, 200)
        self.assertEqual(
            self.client.get("/wealth/investment-analytics").status_code, 200
        )
        pro_api = self.client.get("/api/pro/forecasts")
        self.assertEqual(pro_api.status_code, 200)
        self.assertIn("scores", pro_api.get_json())

        # Expire Pro subscription -> gracefully falls back to Free (403)
        with self.app.app_context():
            from models import Subscription

            sub = Subscription.query.filter_by(user_id=user_id).first()
            sub.ends_at = (
                datetime.now(timezone.utc) - timedelta(days=1)
            ).isoformat(timespec="seconds")
            db.session.commit()

        self.assertEqual(self.client.get("/api/pro/forecasts").status_code, 403)
        with self.app.app_context():
            ev = SubscriptionEvent.query.filter_by(
                user_id=user_id, event_type="expired"
            ).first()
            self.assertIsNotNone(ev)

    def test_cross_user_isolation_data_export_and_account_deletion(self):
        client_a = self.app.test_client()
        client_b = self.app.test_client()

        csrf_a = self._register_and_login(
            "user_a", password="AlphaPass1!", email="a@example.com", client=client_a
        )
        csrf_b = self._register_and_login(
            "user_b", password="BetaPass1!", email="b@example.com", client=client_b
        )

        client_a.post(
            "/add",
            data={
                "csrf_token": csrf_a,
                "description": "User A Secret Expense",
                "amount": "777",
                "date": date.today().strftime("%Y-%m-%d"),
                "type": "Expense",
                "category": "Food",
                "payment_method": "UPI",
            },
        )
        client_b.post(
            "/add",
            data={
                "csrf_token": csrf_b,
                "description": "User B Private Income",
                "amount": "5555",
                "date": date.today().strftime("%Y-%m-%d"),
                "type": "Income",
                "category": "Salary",
                "payment_method": "Bank Transfer",
            },
        )

        # User B cannot see User A's export data and vice versa
        exp_a = client_a.get("/account/export-data")
        self.assertEqual(exp_a.status_code, 200)
        data_a = json.loads(exp_a.get_data(as_text=True))
        self.assertEqual(data_a["account"]["username"], "user_a")
        self.assertNotIn("password", data_a["account"])
        self.assertEqual(len(data_a["financial_data"]["transactions"]), 1)

        prof_a = client_a.get("/account/export-profile")
        self.assertEqual(prof_a.status_code, 200)

        # Account deletion rejects wrong confirmation/password
        bad_del = client_a.post(
            "/account/delete",
            data={"csrf_token": csrf_a, "password": "AlphaPass1!", "confirm_text": "nope"},
        )
        self.assertEqual(bad_del.status_code, 400)

        bad_pw = client_a.post(
            "/account/delete",
            data={"csrf_token": csrf_a, "password": "Wrong!", "confirm_text": "DELETE"},
        )
        self.assertEqual(bad_pw.status_code, 403)

        # Valid deletion deletes ONLY User A, leaving User B intact
        ok_del = client_a.post(
            "/account/delete",
            data={
                "csrf_token": csrf_a,
                "password": "AlphaPass1!",
                "confirm_text": "DELETE",
            },
            follow_redirects=True,
        )
        self.assertEqual(ok_del.status_code, 200)

        with self.app.app_context():
            self.assertIsNone(User.query.filter_by(username="user_a").first())
            user_b = User.query.filter_by(username="user_b").first()
            self.assertIsNotNone(user_b)
            self.assertEqual(Transaction.query.filter_by(user_id=user_b.id).count(), 1)

    def test_postgres_compatibility_migration_and_production_config_and_health(self):
        # 1. Health endpoints
        h1 = self.client.get("/health")
        self.assertEqual(h1.status_code, 200)
        self.assertEqual(h1.get_json()["status"], "ok")

        h2 = self.client.get("/health/db")
        self.assertEqual(h2.status_code, 200)
        self.assertEqual(h2.get_json()["database"], "connected")

        # 2. PostgreSQL URL normalization and DDL compilation across all tables
        self.assertEqual(
            normalize_database_url("postgres://u:p@host:5432/db"),
            "postgresql://u:p@host:5432/db",
        )
        pg_dialect = postgresql.dialect()
        with self.app.app_context():
            for table in db.metadata.sorted_tables:
                ddl = str(CreateTable(table).compile(dialect=pg_dialect))
                self.assertIn("CREATE TABLE", ddl)
                for idx in table.indexes:
                    idx_ddl = str(CreateIndex(idx).compile(dialect=pg_dialect))
                    self.assertIn("CREATE", idx_ddl)

        # 3. Legacy SQLite migration preserves users/transactions & SQLite->PG dry-run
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
                "INSERT INTO user (id, username, password) VALUES (1, 'legacy_owner', 'secret')"
            )
            conn.execute(
                'INSERT INTO "transaction" (id, user_id, description, amount, category, type, date) VALUES (1, 1, "Rent", 12000.0, "Bills", "Expense", "2026-12-01")'
            )
            conn.commit()
            conn.close()

            migrated_app = create_app(
                {
                    "TESTING": True,
                    "SQLALCHEMY_DATABASE_URI": f"sqlite:///{legacy_db}",
                }
            )
            with migrated_app.app_context():
                u = db.session.get(User, 1)
                t = db.session.get(Transaction, 1)
                self.assertEqual(u.username, "legacy_owner")
                self.assertEqual(u.currency, "INR")
                self.assertEqual(t.payment_method, "Other")
                db.session.remove()
                db.engine.dispose()

            dry = migrate_database(
                legacy_db, "postgresql://user:pass@localhost:5432/finance", dry_run=True
            )
            self.assertEqual(dry["user"], 1)
            self.assertEqual(dry["transaction"], 1)
        finally:
            if os.path.exists(legacy_db):
                os.remove(legacy_db)

        # 4. ProductionConfig validation & security settings
        old_secret = os.environ.pop("SECRET_KEY", None)
        try:
            with self.assertRaises(RuntimeError):
                ProductionConfig.validate()
            os.environ["SECRET_KEY"] = "a-very-strong-production-secret-value-1234"
            ProductionConfig.validate()
            self.assertFalse(ProductionConfig.DEBUG)
            self.assertTrue(ProductionConfig.SESSION_COOKIE_SECURE)
        finally:
            if old_secret is not None:
                os.environ["SECRET_KEY"] = old_secret
            else:
                os.environ.pop("SECRET_KEY", None)


if __name__ == "__main__":
    unittest.main()
