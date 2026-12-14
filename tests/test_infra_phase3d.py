from concurrent.futures import ThreadPoolExecutor
from datetime import date
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unittest

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from app import create_app  # noqa: E402
from config import ProductionConfig  # noqa: E402
from models import Transaction, User, db  # noqa: E402
from services.backup_ops import (  # noqa: E402
    create_sqlite_backup,
    restore_sqlite_backup,
    verify_sqlite_backup,
)
from services.market_data import get_market_provider_status  # noqa: E402
from services.observability import report_error_event  # noqa: E402


class InfraPhase3DTestCase(unittest.TestCase):
    def setUp(self):
        self.db_fd, self.db_path = tempfile.mkstemp(suffix=".db")
        self.backup_dir = tempfile.mkdtemp(prefix="fp_backups_")
        self.app = create_app(
            {
                "TESTING": True,
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{self.db_path}",
                "MAIL_BACKEND": "memory",
                "HEALTH_METRICS_TOKEN": "metrics-secret-token-3d",
            }
        )
        self.client = self.app.test_client()

    def tearDown(self):
        with self.app.app_context():
            db.session.remove()
            db.engine.dispose()
        os.close(self.db_fd)
        for suffix in ("", "-wal", "-shm"):
            p = self.db_path + suffix
            if os.path.exists(p):
                os.remove(p)
        if os.path.isdir(self.backup_dir):
            shutil.rmtree(self.backup_dir, ignore_errors=True)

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

    def _register_and_login(self, username="opsuser", client=None):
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

    def test_automated_backup_checksum_retention_tamper_and_isolated_restore(self):
        csrf = self._register_and_login("backup_ops")
        self.client.post(
            "/add",
            data={
                "csrf_token": csrf,
                "description": "Cloud Server Fee",
                "amount": "2400",
                "date": date.today().strftime("%Y-%m-%d"),
                "type": "Expense",
                "category": "Bills",
                "payment_method": "Bank Transfer",
            },
        )

        # Create backup #1 with integrity & SHA-256 verification
        meta1 = create_sqlite_backup(self.db_path, self.backup_dir, keep=2)
        self.assertEqual(meta1["integrity_check"], "ok")
        self.assertTrue(os.path.exists(meta1["backup_path"] + ".sha256"))

        # Verify restore into an isolated target DB
        fd_restored, restored_path = tempfile.mkstemp(suffix=".db")
        os.close(fd_restored)
        try:
            res = restore_sqlite_backup(meta1["backup_path"], restored_path)
            self.assertEqual(res["integrity_check"], "ok")
            self.assertGreaterEqual(res["table_count"], 20)

            conn = sqlite3.connect(restored_path)
            rows = conn.execute('SELECT description, amount FROM "transaction"').fetchall()
            conn.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], "Cloud Server Fee")

            # Tampering backup triggers checksum failure before restore
            with open(meta1["backup_path"], "r+b") as fh:
                fh.seek(0)
                fh.write(b"CORRUPT")
            ok_tamper, msg_tamper = verify_sqlite_backup(meta1["backup_path"])
            self.assertFalse(ok_tamper)
            self.assertIn("Checksum mismatch", msg_tamper)

            # Retention policy (keep=1) prunes older backups cleanly
            time.sleep(0.05)
            meta2 = create_sqlite_backup(self.db_path, self.backup_dir, keep=1)
            time.sleep(0.05)
            meta3 = create_sqlite_backup(self.db_path, self.backup_dir, keep=1)
            remaining = [f for f in os.listdir(self.backup_dir) if f.endswith(".db")]
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0], os.path.basename(meta3["backup_path"]))
            self.assertFalse(os.path.exists(meta2["backup_path"]))
        finally:
            if os.path.exists(restored_path):
                os.remove(restored_path)

    def test_observability_health_metrics_security_email_and_prod_postgres_flag(self):
        csrf = self._register_and_login("obsuser")

        # 1. Password change triggers security alert email in outbox
        csrf_sec = self._get_csrf(path="/account/security")
        self.client.post(
            "/account/security",
            data={
                "csrf_token": csrf_sec,
                "current_password": "StrongPassword!123",
                "new_password": "EvenStronger!456",
                "confirm_password": "EvenStronger!456",
            },
        )
        outbox = self.app.extensions.get("mail_outbox", [])
        self.assertTrue(any("password changed" in m["subject"].lower() for m in outbox))

        # 2. Health DB reports WAL dialect & table count
        h_db = self.client.get("/health/db")
        self.assertEqual(h_db.status_code, 200)
        db_json = h_db.get_json()
        self.assertEqual(db_json["status"], "ok")
        self.assertGreaterEqual(db_json["table_count"], 24)

        # 3. Metrics endpoint requires token and tracks request metrics
        self.assertEqual(self.client.get("/health/metrics").status_code, 403)
        m_ok = self.client.get(
            "/health/metrics",
            headers={"Authorization": "Bearer metrics-secret-token-3d"},
        )
        self.assertEqual(m_ok.status_code, 200)
        m_json = m_ok.get_json()
        self.assertGreaterEqual(m_json["total_requests"], 3)
        self.assertIn("avg_latency_ms", m_json)

        # 4. Market provider diagnostic reports offline/static FX truth
        with self.app.app_context():
            mkt_stat = get_market_provider_status()
            self.assertFalse(mkt_stat["live_fx_enabled"])
            self.assertTrue(mkt_stat["amfi_feed_supported"])
            self.assertFalse(report_error_event(self.app, "test_evt", 500, "/test"))

        # 5. REQUIRE_POSTGRES=1 blocks SQLite in ProductionConfig.validate()
        prev_sec = os.environ.get("SECRET_KEY")
        prev_req = os.environ.get("REQUIRE_POSTGRES")
        prev_url = os.environ.get("DATABASE_URL")
        try:
            os.environ["SECRET_KEY"] = "strong-production-secret-key-2026"
            os.environ["REQUIRE_POSTGRES"] = "1"
            os.environ["DATABASE_URL"] = "sqlite:///database.db"
            with self.assertRaises(RuntimeError):
                ProductionConfig.validate()
            os.environ["DATABASE_URL"] = "postgresql://u:p@localhost:5432/fin"
            ProductionConfig.validate()
        finally:
            for k, v in (
                ("SECRET_KEY", prev_sec),
                ("REQUIRE_POSTGRES", prev_req),
                ("DATABASE_URL", prev_url),
            ):
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v

    def test_large_ledger_performance_and_concurrent_requests(self):
        csrf = self._register_and_login("perfuser")
        with self.app.app_context():
            user = User.query.filter_by(username="perfuser").first()
            user_id = user.id
            bulk = [
                Transaction(
                    user_id=user_id,
                    description=f"Ledger Entry {i}",
                    amount=float(50 + (i % 500)),
                    category="Food" if i % 2 == 0 else "Bills",
                    type="Expense",
                    date=f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}",
                    payment_method="UPI",
                )
                for i in range(300)
            ]
            db.session.bulk_save_objects(bulk)
            db.session.commit()

        # Measure sequential latency on 300-row dashboard & wealth
        t0 = time.perf_counter()
        r_dash = self.client.get("/")
        dash_ms = (time.perf_counter() - t0) * 1000.0
        self.assertEqual(r_dash.status_code, 200)
        self.assertLess(dash_ms, 5000.0)

        # Measure concurrent read requests across 6 worker threads (WAL enabled on file SQLite)
        def _hit_health():
            c = self.app.test_client()
            res = c.get("/health/db")
            return res.status_code

        with ThreadPoolExecutor(max_workers=6) as pool:
            statuses = list(pool.map(lambda _: _hit_health(), range(12)))
        self.assertTrue(all(s == 200 for s in statuses))


if __name__ == "__main__":
    unittest.main()
