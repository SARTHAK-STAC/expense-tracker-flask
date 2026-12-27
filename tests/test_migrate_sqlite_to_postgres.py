import os
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from sqlalchemy import MetaData, Table, create_engine as real_create_engine
from sqlalchemy.engine import Engine

PROJECT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_DIR not in sys.path:
    sys.path.insert(0, PROJECT_DIR)

from app import create_app  # noqa: E402
from models import Category, Plan, Transaction, User, db  # noqa: E402
from scripts import migrate_sqlite_to_postgres as mig_mod  # noqa: E402
from scripts.migrate_sqlite_to_postgres import (  # noqa: E402
    TABLE_ORDER,
    _lock_destination_tables,
    _sync_postgres_id_sequence,
    _verify_postgres_foreign_keys,
    migrate_database,
)


class MigrateSqliteToPostgresTests(unittest.TestCase):
    def setUp(self):
        self._temp_files = []

    def tearDown(self):
        for path in self._temp_files:
            for suf in ("", "-wal", "-shm"):
                p = path + suf
                if os.path.exists(p):
                    os.remove(p)

    def _make_temp_db_path(self, create_file: bool = True) -> str:
        fd, path = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        if not create_file and os.path.exists(path):
            os.remove(path)
        self._temp_files.append(path)
        return path

    def _populate_source_db(self, db_path: str) -> None:
        src_app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "migrate-test-source-secret-key-1234",
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{db_path}",
                "MAIL_BACKEND": "memory",
            }
        )
        try:
            with src_app.app_context():
                user = User(id=7, username="migrated_alice", password="hashed_pw", currency="INR")
                db.session.add(user)
                db.session.flush()
                cat = Category(id=12, user_id=user.id, name="Dining", color="#10b981")
                db.session.add(cat)
                txn = Transaction(
                    id=55,
                    user_id=user.id,
                    description="South Indian Lunch",
                    amount=240.0,
                    category="Dining",
                    type="Expense",
                    date="2026-03-10",
                    payment_method="UPI",
                )
                db.session.add(txn)
                db.session.commit()
        finally:
            with src_app.app_context():
                db.session.remove()
                db.engine.dispose()

    def test_existing_destination_data_aborts_before_writes(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        dst_app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "migrate-test-dst-secret-key-1234",
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{dst_db}",
                "MAIL_BACKEND": "memory",
            }
        )
        try:
            with dst_app.app_context():
                db.session.add(
                    User(id=99, username="existing_dst_user", password="keep", currency="USD")
                )
                db.session.commit()
        finally:
            with dst_app.app_context():
                db.session.remove()
                db.engine.dispose()

        with patch("scripts.migrate_sqlite_to_postgres.create_app") as mock_create_app:
            with self.assertRaises(RuntimeError) as ctx:
                migrate_database(src_db, f"sqlite:///{dst_db}")
            self.assertIn("already contains records", str(ctx.exception))
            mock_create_app.assert_not_called()

        conn = sqlite3.connect(dst_db)
        try:
            users = conn.execute("SELECT id, username FROM user ORDER BY id").fetchall()
            self.assertEqual(users, [(99, "existing_dst_user")])
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM "transaction"').fetchone()[0], 0)
        finally:
            conn.close()

    def test_preexisting_plan_only_destination_aborts_without_deleting_plans(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        conn = sqlite3.connect(dst_db)
        try:
            conn.execute(
                "CREATE TABLE plan ("
                "id INTEGER PRIMARY KEY, code VARCHAR(30) UNIQUE NOT NULL, "
                "name VARCHAR(60) NOT NULL, description VARCHAR(200) NOT NULL DEFAULT '', "
                "price_inr_monthly FLOAT NOT NULL DEFAULT 0.0, "
                "price_usd_monthly FLOAT NOT NULL DEFAULT 0.0, "
                "features_json TEXT NOT NULL DEFAULT '[]', active BOOLEAN NOT NULL DEFAULT 1)"
            )
            conn.execute(
                "INSERT INTO plan (id, code, name, description) VALUES "
                "(1, 'enterprise', 'Enterprise', 'Pre-existing custom plan')"
            )
            conn.commit()
        finally:
            conn.close()

        with self.assertRaises(RuntimeError):
            migrate_database(src_db, f"sqlite:///{dst_db}")

        check = sqlite3.connect(dst_db)
        try:
            plans = check.execute("SELECT id, code, name FROM plan").fetchall()
            self.assertEqual(plans, [(1, "enterprise", "Enterprise")])
        finally:
            check.close()

    def test_preexisting_default_code_plans_abort_without_deleting_plans(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        conn = sqlite3.connect(dst_db)
        try:
            conn.execute(
                "CREATE TABLE plan ("
                "id INTEGER PRIMARY KEY, code VARCHAR(30) UNIQUE NOT NULL, "
                "name VARCHAR(60) NOT NULL, description VARCHAR(200) NOT NULL DEFAULT '', "
                "price_inr_monthly FLOAT NOT NULL DEFAULT 0.0, "
                "price_usd_monthly FLOAT NOT NULL DEFAULT 0.0, "
                "features_json TEXT NOT NULL DEFAULT '[]', active BOOLEAN NOT NULL DEFAULT 1)"
            )
            conn.execute(
                "INSERT INTO plan (id, code, name, description, price_inr_monthly) VALUES "
                "(1, 'free', 'Existing Free', 'Pre-existing free plan', 0.0), "
                "(2, 'pro', 'Existing Pro', 'Pre-existing pro plan', 499.0)"
            )
            conn.commit()
        finally:
            conn.close()

        with patch("scripts.migrate_sqlite_to_postgres.create_app") as mock_create_app:
            with self.assertRaises(RuntimeError):
                migrate_database(src_db, f"sqlite:///{dst_db}")
            mock_create_app.assert_not_called()

        check = sqlite3.connect(dst_db)
        try:
            plans = check.execute(
                "SELECT id, code, name, price_inr_monthly FROM plan ORDER BY id"
            ).fetchall()
            self.assertEqual(
                plans,
                [(1, "free", "Existing Free", 0.0), (2, "pro", "Existing Pro", 499.0)],
            )
        finally:
            check.close()

    def test_normal_create_app_seeds_plans_and_skip_flag_disables_seeding(self):
        normal_db = self._make_temp_db_path()
        skipped_db = self._make_temp_db_path()

        normal_app = create_app(
            {
                "TESTING": True,
                "SECRET_KEY": "plan-seed-normal-key-1234",
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{normal_db}",
                "MAIL_BACKEND": "memory",
            }
        )
        try:
            with normal_app.app_context():
                codes = [p.code for p in Plan.query.order_by(Plan.code.asc()).all()]
                self.assertEqual(codes, ["free", "pro"])
        finally:
            with normal_app.app_context():
                db.session.remove()
                db.engine.dispose()

        skipped_app = create_app(
            {
                "TESTING": True,
                "SKIP_PLAN_SEEDING": True,
                "SECRET_KEY": "plan-seed-skipped-key-1234",
                "SQLALCHEMY_DATABASE_URI": f"sqlite:///{skipped_db}",
                "MAIL_BACKEND": "memory",
            }
        )
        try:
            with skipped_app.app_context():
                self.assertEqual(Plan.query.count(), 0)
        finally:
            with skipped_app.app_context():
                db.session.remove()
                db.engine.dispose()

    def test_migration_initializes_target_with_skip_plan_seeding(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        seen_configs = []
        plan_counts_at_verify = []
        orig_verify = mig_mod._verify_destination_empty_in_tx

        def spy_create_app(cfg=None):
            seen_configs.append(dict(cfg or {}))
            return create_app(cfg)

        def spy_verify(dst_conn, dst_meta):
            if "plan" in dst_meta.tables:
                plan_counts_at_verify.append(
                    dst_conn.execute(dst_meta.tables["plan"].select()).fetchall()
                )
            return orig_verify(dst_conn, dst_meta)

        with (
            patch("scripts.migrate_sqlite_to_postgres.create_app", side_effect=spy_create_app),
            patch.object(mig_mod, "_verify_destination_empty_in_tx", side_effect=spy_verify),
        ):
            migrate_database(src_db, f"sqlite:///{dst_db}")

        self.assertEqual(len(seen_configs), 1)
        self.assertIs(seen_configs[0].get("SKIP_PLAN_SEEDING"), True)
        self.assertEqual(plan_counts_at_verify, [[]])

    def test_concurrent_plan_insertion_before_lock_aborts_without_deletes(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        orig_cleanup = mig_mod._cleanup_flask_app

        def inject_concurrent_plan_before_lock(flask_app):
            orig_cleanup(flask_app)
            # Simulate a concurrent writer inserting a plan between create_app() and LOCK TABLE
            tamper_conn = sqlite3.connect(dst_db)
            try:
                tamper_conn.execute(
                    "INSERT INTO plan "
                    "(id, code, name, description, price_inr_monthly, price_usd_monthly, features_json, active) "
                    "VALUES (1, 'free', 'Concurrent Free', 'Inserted concurrently', 49.0, 1.0, '[]', 1)"
                )
                tamper_conn.commit()
            finally:
                tamper_conn.close()

        with patch.object(
            mig_mod, "_cleanup_flask_app", side_effect=inject_concurrent_plan_before_lock
        ):
            with self.assertRaises(RuntimeError) as ctx:
                migrate_database(src_db, f"sqlite:///{dst_db}")
            self.assertIn("plan", str(ctx.exception).lower())

        check = sqlite3.connect(dst_db)
        try:
            row = check.execute(
                "SELECT id, code, name, price_inr_monthly FROM plan WHERE code = 'free'"
            ).fetchone()
            self.assertEqual(row, (1, "free", "Concurrent Free", 49.0))
            self.assertEqual(check.execute("SELECT COUNT(*) FROM user").fetchone()[0], 0)
        finally:
            check.close()

    def test_destination_locks_acquired_in_order_before_in_tx_emptiness_check(self):
        class _StubPgDialect:
            name = "postgresql"

        class _StubLockConn:
            def __init__(self):
                self.dialect = _StubPgDialect()
                self.statements = []

            def execute(self, statement):
                self.statements.append(str(statement))

        # Verify PostgreSQL EXCLUSIVE locks follow TABLE_ORDER deterministically for existing tables
        stub_meta = MetaData()
        existing_subset = ("transaction", "user", "plan", "broker_sync_log")
        for tbl in existing_subset:
            Table(tbl, stub_meta)
        lock_conn = _StubLockConn()
        _lock_destination_tables(lock_conn, stub_meta)
        expected_order = [t for t in TABLE_ORDER if t in existing_subset]
        self.assertEqual(
            lock_conn.statements,
            [f'LOCK TABLE "{t}" IN EXCLUSIVE MODE' for t in expected_order],
        )

        # Verify migrate_database() locks before emptiness check and never deletes destination rows
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        events = []
        orig_lock = mig_mod._lock_destination_tables
        orig_verify = mig_mod._verify_destination_empty_in_tx
        orig_table_insert = Table.insert
        orig_table_delete = Table.delete

        def spy_lock(dst_conn, dst_meta):
            events.append("lock")
            return orig_lock(dst_conn, dst_meta)

        def spy_verify(dst_conn, dst_meta):
            events.append("verify_empty")
            return orig_verify(dst_conn, dst_meta)

        def spy_delete(table_self, *args, **kwargs):
            events.append(f"delete:{table_self.name}")
            return orig_table_delete(table_self, *args, **kwargs)

        def spy_insert(table_self, *args, **kwargs):
            events.append(f"insert:{table_self.name}")
            return orig_table_insert(table_self, *args, **kwargs)

        with (
            patch.object(mig_mod, "_lock_destination_tables", side_effect=spy_lock),
            patch.object(mig_mod, "_verify_destination_empty_in_tx", side_effect=spy_verify),
            patch.object(Table, "delete", side_effect=spy_delete, autospec=True),
            patch.object(Table, "insert", side_effect=spy_insert, autospec=True),
        ):
            migrate_database(src_db, f"sqlite:///{dst_db}")

        self.assertGreaterEqual(len(events), 3)
        self.assertEqual(events[:2], ["lock", "verify_empty"])
        self.assertTrue(all(ev.startswith("insert:") for ev in events[2:]))

    def test_empty_destination_migrates_successfully_preserving_ids(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        # Assign non-default plan IDs in source to verify source plans keep original IDs
        src_conn = sqlite3.connect(src_db)
        try:
            src_conn.execute("UPDATE plan SET id = 10 WHERE code = 'free'")
            src_conn.execute("UPDATE plan SET id = 20 WHERE code = 'pro'")
            src_conn.commit()
        finally:
            src_conn.close()

        counts = migrate_database(src_db, f"sqlite:///{dst_db}")
        self.assertEqual(counts["user"], 1)
        self.assertEqual(counts["category"], 1)
        self.assertEqual(counts["transaction"], 1)
        self.assertEqual(counts["plan"], 2)

        conn = sqlite3.connect(dst_db)
        try:
            self.assertEqual(
                conn.execute("SELECT id, username, currency FROM user").fetchall(),
                [(7, "migrated_alice", "INR")],
            )
            self.assertEqual(
                conn.execute("SELECT id, user_id, name FROM category").fetchall(),
                [(12, 7, "Dining")],
            )
            self.assertEqual(
                conn.execute(
                    'SELECT id, user_id, description, amount FROM "transaction"'
                ).fetchall(),
                [(55, 7, "South Indian Lunch", 240.0)],
            )
            self.assertEqual(
                conn.execute("SELECT id, code, name FROM plan ORDER BY id").fetchall(),
                [(10, "free", "Free"), (20, "pro", "Pro")],
            )
        finally:
            conn.close()

    def test_insertion_failure_rolls_back_all_destination_inserts_and_disposes_engines(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        created_engines = []
        disposed_ids = []
        orig_dispose = Engine.dispose
        orig_table_insert = Table.insert

        def tracked_create_engine(url, *args, **kwargs):
            eng = real_create_engine(url, *args, **kwargs)
            created_engines.append(eng)
            return eng

        def spy_dispose(engine_self, *args, **kwargs):
            disposed_ids.append(id(engine_self))
            return orig_dispose(engine_self, *args, **kwargs)

        def failing_insert(table_self, *args, **kwargs):
            if table_self.name == "transaction":
                raise RuntimeError("simulated transaction insert failure")
            return orig_table_insert(table_self, *args, **kwargs)

        with (
            patch("scripts.migrate_sqlite_to_postgres.create_engine", side_effect=tracked_create_engine),
            patch.object(Engine, "dispose", side_effect=spy_dispose, autospec=True),
            patch.object(Table, "insert", side_effect=failing_insert, autospec=True),
        ):
            with self.assertRaises(RuntimeError) as ctx:
                migrate_database(src_db, f"sqlite:///{dst_db}")
            self.assertIn("simulated transaction insert failure", str(ctx.exception))

        # src_engine, pre_dst_engine, and dst_engine were all created and disposed
        self.assertGreaterEqual(len(created_engines), 3)
        for eng in created_engines:
            self.assertIn(id(eng), disposed_ids)

        # Earlier writes (plan, user, category) in the same transaction were rolled back
        conn = sqlite3.connect(dst_db)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM user").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM category").fetchone()[0], 0)
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM "transaction"').fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM plan").fetchone()[0], 0)
        finally:
            conn.close()

    def test_cleanup_exception_does_not_mask_original_migration_error(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        tracked = []
        disposed_ids = []
        orig_dispose = Engine.dispose

        def tracked_create_engine(url, *args, **kwargs):
            eng = real_create_engine(url, *args, **kwargs)
            tracked.append(eng)
            return eng

        def broken_dispose(engine_self, *args, **kwargs):
            disposed_ids.append(id(engine_self))
            orig_dispose(engine_self, *args, **kwargs)
            # Raise only for the migration target engine (tracked[2]), never the preflight engine (tracked[1])
            if len(tracked) >= 3 and id(engine_self) == id(tracked[2]):
                raise RuntimeError("secondary dispose error")

        with (
            patch("scripts.migrate_sqlite_to_postgres.create_engine", side_effect=tracked_create_engine),
            patch.object(Engine, "dispose", side_effect=broken_dispose, autospec=True),
            patch(
                "scripts.migrate_sqlite_to_postgres._verify_destination_empty_in_tx",
                side_effect=ValueError("primary migration failure"),
            ),
        ):
            with self.assertRaises(ValueError) as ctx:
                migrate_database(src_db, f"sqlite:///{dst_db}")
            self.assertIn("primary migration failure", str(ctx.exception))

        for eng in tracked:
            self.assertIn(id(eng), disposed_ids)

    def test_flask_app_cleanup_occurs_on_success_and_failure(self):
        src_db = self._make_temp_db_path()
        dst_db_ok = self._make_temp_db_path()
        dst_db_fail = self._make_temp_db_path()
        self._populate_source_db(src_db)

        remove_calls = []
        disposed_engines = []
        target_engine_ids = []
        orig_remove = db.session.remove
        orig_dispose = Engine.dispose
        orig_cleanup = mig_mod._cleanup_flask_app

        def spy_remove():
            remove_calls.append(True)
            return orig_remove()

        def spy_dispose(engine_self, *args, **kwargs):
            disposed_engines.append((id(engine_self), engine_self.url.database))
            return orig_dispose(engine_self, *args, **kwargs)

        def spy_cleanup(flask_app):
            with flask_app.app_context():
                target_engine_ids.append(id(db.engine))
            return orig_cleanup(flask_app)

        # Success path executes explicit target-app cleanup and disposes target_app engine
        with (
            patch.object(db.session, "remove", side_effect=spy_remove),
            patch.object(Engine, "dispose", side_effect=spy_dispose, autospec=True),
            patch.object(mig_mod, "_cleanup_flask_app", side_effect=spy_cleanup),
        ):
            migrate_database(src_db, f"sqlite:///{dst_db_ok}")
        self.assertGreaterEqual(len(remove_calls), 1)
        self.assertEqual(len(target_engine_ids), 1)
        self.assertIn(target_engine_ids[0], [eid for eid, _ in disposed_engines])

        # Failure inside create_app() (ensure_schema raising) still cleans up target_app via app.py
        remove_calls.clear()
        disposed_engines.clear()
        with (
            patch.object(db.session, "remove", side_effect=spy_remove),
            patch.object(Engine, "dispose", side_effect=spy_dispose, autospec=True),
            patch("app.ensure_schema", side_effect=RuntimeError("boom in ensure_schema")),
        ):
            with self.assertRaises(RuntimeError):
                migrate_database(src_db, f"sqlite:///{dst_db_fail}")
        self.assertGreaterEqual(len(remove_calls), 1)
        fail_dst_disposals = [
            p for _, p in disposed_engines if p and os.path.abspath(p) == os.path.abspath(dst_db_fail)
        ]
        # 1 from pre_dst_engine + 1 from failed target_app inside create_app()
        self.assertEqual(len(fail_dst_disposals), 2)

    def test_insertion_failure_after_create_app_cleans_up_flask_app_and_preserves_error(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        dst_db_err = self._make_temp_db_path()
        self._populate_source_db(src_db)

        remove_calls = []
        disposed_ids = []
        target_engine_ids = []
        orig_remove = db.session.remove
        orig_dispose = Engine.dispose
        orig_cleanup = mig_mod._cleanup_flask_app
        orig_table_insert = Table.insert

        def spy_remove():
            remove_calls.append(True)
            return orig_remove()

        def spy_dispose(engine_self, *args, **kwargs):
            disposed_ids.append(id(engine_self))
            return orig_dispose(engine_self, *args, **kwargs)

        def spy_cleanup(flask_app):
            with flask_app.app_context():
                target_engine_ids.append(id(db.engine))
            return orig_cleanup(flask_app)

        def failing_txn_insert(table_self, *args, **kwargs):
            if table_self.name == "transaction":
                raise ValueError("simulated post-create_app insert failure")
            return orig_table_insert(table_self, *args, **kwargs)

        # Case 1: insertion fails after create_app() succeeds -> target_app session/engine still cleaned up
        with (
            patch.object(db.session, "remove", side_effect=spy_remove),
            patch.object(Engine, "dispose", side_effect=spy_dispose, autospec=True),
            patch.object(mig_mod, "_cleanup_flask_app", side_effect=spy_cleanup),
            patch.object(Table, "insert", side_effect=failing_txn_insert, autospec=True),
        ):
            with self.assertRaises(ValueError) as ctx:
                migrate_database(src_db, f"sqlite:///{dst_db}")
            self.assertIn("simulated post-create_app insert failure", str(ctx.exception))

        self.assertGreaterEqual(len(remove_calls), 1)
        self.assertEqual(len(target_engine_ids), 1)
        self.assertIn(target_engine_ids[0], disposed_ids)

        check_rb = sqlite3.connect(dst_db)
        try:
            self.assertEqual(check_rb.execute("SELECT COUNT(*) FROM user").fetchone()[0], 0)
            self.assertEqual(check_rb.execute("SELECT COUNT(*) FROM plan").fetchone()[0], 0)
            self.assertEqual(check_rb.execute('SELECT COUNT(*) FROM "transaction"').fetchone()[0], 0)
        finally:
            check_rb.close()

        # Case 2: session.remove() raises inside _cleanup_flask_app AND engine.dispose() raises ->
        # original session.remove() exception is preserved and both engines still attempt disposal
        in_cleanup = False
        remove_failed = False

        def tracked_cleanup(flask_app):
            nonlocal in_cleanup
            in_cleanup = True
            try:
                return orig_cleanup(flask_app)
            finally:
                in_cleanup = False

        def broken_remove():
            nonlocal remove_failed
            if in_cleanup:
                remove_failed = True
                raise ValueError("original session remove error")
            return orig_remove()

        dispose_after_remove_calls = []

        def tracked_broken_dispose(engine_self, *args, **kwargs):
            orig_dispose(engine_self, *args, **kwargs)
            if remove_failed:
                dispose_after_remove_calls.append(id(engine_self))
                raise RuntimeError("secondary engine dispose error")

        with (
            patch.object(mig_mod, "_cleanup_flask_app", side_effect=tracked_cleanup),
            patch.object(db.session, "remove", side_effect=broken_remove),
            patch.object(Engine, "dispose", side_effect=tracked_broken_dispose, autospec=True),
        ):
            with self.assertRaises(ValueError) as ctx2:
                migrate_database(src_db, f"sqlite:///{dst_db_err}")
            self.assertIn("original session remove error", str(ctx2.exception))
        self.assertTrue(remove_failed)
        self.assertGreaterEqual(len(dispose_after_remove_calls), 2)

        # Case 3: engine dispose raises after insertion failure -> original insertion exception is preserved
        insert_failed = False

        def tracked_failing_insert(table_self, *args, **kwargs):
            nonlocal insert_failed
            if table_self.name == "transaction":
                insert_failed = True
                raise ValueError("simulated post-create_app insert failure")
            return orig_table_insert(table_self, *args, **kwargs)

        def broken_engine_dispose(engine_self, *args, **kwargs):
            orig_dispose(engine_self, *args, **kwargs)
            if insert_failed:
                raise RuntimeError("secondary engine dispose error")

        dst_db_err2 = self._make_temp_db_path()
        with (
            patch.object(Engine, "dispose", side_effect=broken_engine_dispose, autospec=True),
            patch.object(Table, "insert", side_effect=tracked_failing_insert, autospec=True),
        ):
            with self.assertRaises(ValueError) as ctx3:
                migrate_database(src_db, f"sqlite:///{dst_db_err2}")
            self.assertIn("simulated post-create_app insert failure", str(ctx3.exception))
        self.assertTrue(insert_failed)

    def test_dry_run_is_readonly_and_disposes_source_engine_on_error(self):
        src_db = self._make_temp_db_path()
        dst_db_missing = self._make_temp_db_path(create_file=False)
        self._populate_source_db(src_db)

        with patch("scripts.migrate_sqlite_to_postgres.create_app") as mock_create_app:
            counts = migrate_database(src_db, f"sqlite:///{dst_db_missing}", dry_run=True)
            mock_create_app.assert_not_called()

        self.assertEqual(counts["user"], 1)
        self.assertEqual(counts["transaction"], 1)
        self.assertFalse(os.path.exists(dst_db_missing))

        tracked = []
        disposed_ids = []
        orig_dispose = Engine.dispose

        def tracked_create_engine(url, *args, **kwargs):
            eng = real_create_engine(url, *args, **kwargs)
            tracked.append(eng)
            return eng

        def spy_dispose(engine_self, *args, **kwargs):
            disposed_ids.append(id(engine_self))
            return orig_dispose(engine_self, *args, **kwargs)

        with (
            patch("scripts.migrate_sqlite_to_postgres.create_engine", side_effect=tracked_create_engine),
            patch.object(Engine, "dispose", side_effect=spy_dispose, autospec=True),
            patch.object(Engine, "connect", side_effect=RuntimeError("dry run read error")),
        ):
            with self.assertRaises(RuntimeError):
                migrate_database(src_db, f"sqlite:///{dst_db_missing}", dry_run=True)

        self.assertEqual(len(tracked), 1)
        self.assertIn(id(tracked[0]), disposed_ids)

    def test_postgres_sequence_sync_checks_serial_sequence(self):
        class _ScalarResult:
            def __init__(self, value):
                self._value = value

            def scalar(self):
                return self._value

        class _StubPgConn:
            def __init__(self, seq_name, max_id):
                self.seq_name = seq_name
                self.max_id = max_id
                self.calls = []

            def execute(self, statement, params=None):
                sql = str(statement)
                self.calls.append((sql, params))
                if "pg_get_serial_sequence" in sql:
                    return _ScalarResult(self.seq_name)
                if "SELECT MAX(id)" in sql:
                    return _ScalarResult(self.max_id)
                if "setval" in sql:
                    return _ScalarResult(params["val"])
                raise AssertionError(f"Unexpected SQL: {sql}")

        # Positive max(id): is_called=True so next generated ID is max(id) + 1 (56)
        conn_serial = _StubPgConn("public.user_id_seq", 55)
        _sync_postgres_id_sequence(conn_serial, "user")
        setval_pos = [
            (sql, params) for sql, params in conn_serial.calls if "setval" in sql
        ]
        self.assertEqual(len(setval_pos), 1)
        self.assertIn("CAST(:seq_name AS regclass)", setval_pos[0][0])
        self.assertEqual(
            setval_pos[0][1],
            {"seq_name": "public.user_id_seq", "val": 55, "is_called": True},
        )

        # Zero max(id): val=1, is_called=False so next generated ID is 1 (avoids MINVALUE out-of-bounds)
        conn_zero = _StubPgConn("public.user_id_seq", 0)
        _sync_postgres_id_sequence(conn_zero, "user")
        setval_zero = [
            (sql, params) for sql, params in conn_zero.calls if "setval" in sql
        ]
        self.assertEqual(len(setval_zero), 1)
        self.assertIn("CAST(:seq_name AS regclass)", setval_zero[0][0])
        self.assertEqual(
            setval_zero[0][1],
            {"seq_name": "public.user_id_seq", "val": 1, "is_called": False},
        )

        # Empty table (max(id) is None): val=1, is_called=False so next generated ID is 1
        conn_empty = _StubPgConn("public.user_id_seq", None)
        _sync_postgres_id_sequence(conn_empty, "user")
        setval_empty = [
            (sql, params) for sql, params in conn_empty.calls if "setval" in sql
        ]
        self.assertEqual(len(setval_empty), 1)
        self.assertIn("CAST(:seq_name AS regclass)", setval_empty[0][0])
        self.assertEqual(
            setval_empty[0][1],
            {"seq_name": "public.user_id_seq", "val": 1, "is_called": False},
        )

        conn_no_serial = _StubPgConn(None, 55)
        _sync_postgres_id_sequence(conn_no_serial, "custom_id_table")
        self.assertFalse(any("setval" in sql for sql, _ in conn_no_serial.calls))

    def test_missing_destination_column_aborts_and_rolls_back(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        # Add an unmapped extra column to source 'transaction' that does not exist in destination
        src_conn = sqlite3.connect(src_db)
        try:
            src_conn.execute('ALTER TABLE "transaction" ADD COLUMN legacy_note TEXT')
            src_conn.execute('UPDATE "transaction" SET legacy_note = \'keep me\' WHERE id = 55')
            src_conn.commit()
        finally:
            src_conn.close()

        with self.assertRaises(RuntimeError) as ctx:
            migrate_database(src_db, f"sqlite:///{dst_db}")
        msg = str(ctx.exception)
        self.assertIn("transaction", msg)
        self.assertIn("legacy_note", msg)

        # Earlier writes (user, plan, category) were rolled back cleanly
        check = sqlite3.connect(dst_db)
        try:
            self.assertEqual(check.execute("SELECT COUNT(*) FROM user").fetchone()[0], 0)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM category").fetchone()[0], 0)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM plan").fetchone()[0], 0)
            self.assertEqual(check.execute('SELECT COUNT(*) FROM "transaction"').fetchone()[0], 0)
        finally:
            check.close()

    def test_source_table_missing_from_destination_aborts_and_rolls_back(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        # Case A: TABLE_ORDER table present in source is absent from destination schema
        orig_cleanup = mig_mod._cleanup_flask_app

        def drop_dst_category(flask_app):
            orig_cleanup(flask_app)
            conn = sqlite3.connect(dst_db)
            try:
                conn.execute("DROP TABLE category")
                conn.commit()
            finally:
                conn.close()

        with patch.object(mig_mod, "_cleanup_flask_app", side_effect=drop_dst_category):
            with self.assertRaises(RuntimeError) as ctx:
                migrate_database(src_db, f"sqlite:///{dst_db}")
        self.assertIn("category", str(ctx.exception))

        check_a = sqlite3.connect(dst_db)
        try:
            self.assertEqual(check_a.execute("SELECT COUNT(*) FROM user").fetchone()[0], 0)
            self.assertEqual(check_a.execute("SELECT COUNT(*) FROM plan").fetchone()[0], 0)
        finally:
            check_a.close()

        # Case B: Unlisted source table containing data aborts rather than silently omitting data
        dst_db2 = self._make_temp_db_path()
        src_conn = sqlite3.connect(src_db)
        try:
            src_conn.execute(
                "CREATE TABLE unlisted_audit (id INTEGER PRIMARY KEY, detail TEXT NOT NULL)"
            )
            src_conn.execute("INSERT INTO unlisted_audit (id, detail) VALUES (1, 'important')")
            src_conn.commit()
        finally:
            src_conn.close()

        with self.assertRaises(RuntimeError) as ctx2:
            migrate_database(src_db, f"sqlite:///{dst_db2}")
        self.assertIn("unlisted_audit", str(ctx2.exception))

        check_b = sqlite3.connect(dst_db2)
        try:
            self.assertEqual(check_b.execute("SELECT COUNT(*) FROM user").fetchone()[0], 0)
        finally:
            check_b.close()

    def test_older_sqlite_without_newer_optional_tables_or_default_cols_migrates_cleanly(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()

        # Legacy SQLite source lacking newer optional tables (e.g. broker_connection, ai_usage_log)
        # and lacking destination-only nullable columns (email, display_name, locked_until, created_at, last_login_at)
        src_conn = sqlite3.connect(src_db)
        try:
            src_conn.executescript(
                """
                CREATE TABLE user (
                    id INTEGER PRIMARY KEY,
                    username VARCHAR(50) UNIQUE NOT NULL,
                    password VARCHAR(200) NOT NULL,
                    email_verified BOOLEAN NOT NULL DEFAULT 0,
                    country VARCHAR(10) NOT NULL DEFAULT 'IN',
                    currency VARCHAR(10) NOT NULL DEFAULT 'INR',
                    timezone VARCHAR(60) NOT NULL DEFAULT 'Asia/Kolkata',
                    monthly_income_target FLOAT NOT NULL DEFAULT 0.0,
                    onboarding_completed BOOLEAN NOT NULL DEFAULT 0,
                    failed_login_attempts INTEGER NOT NULL DEFAULT 0,
                    privacy_analytics_opt_in BOOLEAN NOT NULL DEFAULT 1,
                    data_retention_days INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE "transaction" (
                    id INTEGER PRIMARY KEY,
                    user_id INTEGER NOT NULL,
                    description VARCHAR(100) NOT NULL,
                    amount FLOAT NOT NULL,
                    category VARCHAR(50) NOT NULL,
                    type VARCHAR(20) NOT NULL,
                    date VARCHAR(20) NOT NULL,
                    payment_method VARCHAR(30) NOT NULL DEFAULT 'Other'
                );
                INSERT INTO user (id, username, password) VALUES (3, 'legacy_only', 'hash');
                INSERT INTO "transaction" (id, user_id, description, amount, category, type, date)
                VALUES (19, 3, 'Bus Pass', 120.0, 'Travel', 'Expense', '2026-02-15');
                """
            )
            src_conn.commit()
        finally:
            src_conn.close()

        # Also add a destination-only column with an explicit SQL DEFAULT to confirm it stays supported
        orig_cleanup = mig_mod._cleanup_flask_app

        def add_dst_default_col(flask_app):
            orig_cleanup(flask_app)
            conn = sqlite3.connect(dst_db)
            try:
                conn.execute(
                    "ALTER TABLE user ADD COLUMN dst_only_flag INTEGER NOT NULL DEFAULT 7"
                )
                conn.commit()
            finally:
                conn.close()

        with patch.object(mig_mod, "_cleanup_flask_app", side_effect=add_dst_default_col):
            counts = migrate_database(src_db, f"sqlite:///{dst_db}")
        self.assertEqual(counts["user"], 1)
        self.assertEqual(counts["transaction"], 1)
        self.assertEqual(counts["broker_connection"], 0)
        self.assertEqual(counts["ai_usage_log"], 0)
        self.assertEqual(counts["plan"], 0)

        dst_conn = sqlite3.connect(dst_db)
        try:
            self.assertEqual(
                dst_conn.execute(
                    "SELECT id, username, currency, email, dst_only_flag FROM user"
                ).fetchall(),
                [(3, "legacy_only", "INR", None, 7)],
            )
            self.assertEqual(
                dst_conn.execute(
                    'SELECT id, user_id, description, payment_method FROM "transaction"'
                ).fetchall(),
                [(19, 3, "Bus Pass", "Other")],
            )
        finally:
            dst_conn.close()

    def test_post_migration_verification_failure_rolls_back_all_inserts(self):
        src_db = self._make_temp_db_path()
        dst_db = self._make_temp_db_path()
        self._populate_source_db(src_db)

        orig_verify_post = mig_mod._verify_post_migration

        def tamper_dst_before_verify(
            src_conn, dst_conn, src_meta, dst_meta, counts, dst_inspector
        ):
            # Delete an already-inserted row inside the uncommitted tx so verification catches mismatch
            dst_conn.execute(dst_meta.tables["transaction"].delete())
            return orig_verify_post(
                src_conn, dst_conn, src_meta, dst_meta, counts, dst_inspector
            )

        with patch.object(mig_mod, "_verify_post_migration", side_effect=tamper_dst_before_verify):
            with self.assertRaises(RuntimeError) as ctx:
                migrate_database(src_db, f"sqlite:///{dst_db}")
        self.assertIn("row count mismatch", str(ctx.exception).lower())

        # Whole destination transaction rolled back cleanly
        check = sqlite3.connect(dst_db)
        try:
            self.assertEqual(check.execute("SELECT COUNT(*) FROM user").fetchone()[0], 0)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM category").fetchone()[0], 0)
            self.assertEqual(check.execute("SELECT COUNT(*) FROM plan").fetchone()[0], 0)
            self.assertEqual(check.execute('SELECT COUNT(*) FROM "transaction"').fetchone()[0], 0)
        finally:
            check.close()

        # Verify PostgreSQL foreign-key validation runs SET CONSTRAINTS ALL IMMEDIATE and catches orphans
        class _PgDialect:
            name = "postgresql"

        class _StubPgFkConn:
            def __init__(self, orphan_row):
                self.dialect = _PgDialect()
                self.orphan_row = orphan_row
                self.sqls = []

            def execute(self, stmt):
                sql = str(stmt)
                self.sqls.append(sql)
                return self

            def first(self):
                return self.orphan_row

        class _StubInspector:
            def get_foreign_keys(self, tbl):
                if tbl == "transaction":
                    return [
                        {
                            "referred_table": "user",
                            "constrained_columns": ["user_id"],
                            "referred_columns": ["id"],
                        }
                    ]
                return []

        pg_meta = MetaData()
        Table("user", pg_meta)
        Table("transaction", pg_meta)

        ok_conn = _StubPgFkConn(orphan_row=None)
        _verify_postgres_foreign_keys(ok_conn, pg_meta, _StubInspector())
        self.assertTrue(any("SET CONSTRAINTS ALL IMMEDIATE" in s for s in ok_conn.sqls))
        self.assertTrue(any("NOT EXISTS" in s for s in ok_conn.sqls))

        bad_conn = _StubPgFkConn(orphan_row=(1,))
        with self.assertRaises(RuntimeError) as fk_ctx:
            _verify_postgres_foreign_keys(bad_conn, pg_meta, _StubInspector())
        self.assertIn("Foreign-key integrity violation", str(fk_ctx.exception))


if __name__ == "__main__":
    unittest.main()
