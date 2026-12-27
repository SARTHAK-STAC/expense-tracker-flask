"""Migrate existing SQLite database records safely to a PostgreSQL database.

Usage:
    python scripts/migrate_sqlite_to_postgres.py \
        --sqlite instance/database.db \
        --postgres postgresql://user:pass@host:5432/dbname \
        [--dry-run]
"""

import argparse
import os
import sys

from sqlalchemy import create_engine, func, inspect, MetaData, select, text

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from app import create_app  # noqa: E402
from config import normalize_database_url  # noqa: E402
from models import db  # noqa: E402

TABLE_ORDER = (
    "user",
    "plan",
    "subscription",
    "subscription_event",
    "user_session",
    "auth_token",
    "category",
    "transaction",
    "budget",
    "goal",
    "recurring_payment",
    "net_worth_account",
    "net_worth_snapshot",
    "financial_instrument",
    "portfolio",
    "investment_asset",
    "fixed_deposit_details",
    "bond_details",
    "corporate_action",
    "investment_transaction",
    "investment_lot",
    "investment_income",
    "asset_valuation",
    "asset_price",
    "market_price_cache",
    "ai_usage_log",
    "broker_connection",
    "external_position",
    "broker_sync_log",
)


def _table_has_rows(conn, table_obj) -> bool:
    return conn.execute(select(1).select_from(table_obj).limit(1)).first() is not None


def _cleanup_flask_app(flask_app) -> None:
    """Remove the scoped SQLAlchemy session and dispose the engine for a Flask app."""
    with flask_app.app_context():
        cleanup_exc: BaseException | None = None
        try:
            db.session.remove()
        except BaseException as exc:
            cleanup_exc = exc
        try:
            db.engine.dispose()
        except BaseException as exc:
            if cleanup_exc is None:
                cleanup_exc = exc
        if cleanup_exc is not None:
            raise cleanup_exc


def _lock_destination_tables(dst_conn, dst_meta: MetaData) -> None:
    """Acquire deterministic PostgreSQL EXCLUSIVE locks on existing destination tables."""
    if dst_conn.dialect.name != "postgresql":
        return
    for table_name in TABLE_ORDER:
        if table_name in dst_meta.tables:
            dst_conn.execute(text(f'LOCK TABLE "{table_name}" IN EXCLUSIVE MODE'))


def _verify_destination_empty_pre_init(pre_dst_engine) -> None:
    """Verify no migrated destination table already holds records before create_app() runs."""
    pre_meta = MetaData()
    pre_meta.reflect(bind=pre_dst_engine)
    with pre_dst_engine.connect() as pre_conn:
        for table_name in TABLE_ORDER:
            if table_name in pre_meta.tables and _table_has_rows(
                pre_conn, pre_meta.tables[table_name]
            ):
                raise RuntimeError(
                    f"Destination table '{table_name}' already contains records; "
                    "aborting migration without modifying destination."
                )


def _verify_destination_empty_in_tx(dst_conn, dst_meta: MetaData) -> None:
    """Verify destination tables are empty inside the locked transaction before any writes."""
    for table_name in TABLE_ORDER:
        if table_name not in dst_meta.tables:
            continue
        if _table_has_rows(dst_conn, dst_meta.tables[table_name]):
            raise RuntimeError(
                f"Destination table '{table_name}' already contains records; "
                "aborting migration before modifying destination."
            )


def _verify_no_unlisted_source_tables_with_data(src_conn, src_meta: MetaData) -> None:
    """Abort if the source SQLite database has non-internal tables outside TABLE_ORDER with rows."""
    listed = set(TABLE_ORDER)
    for table_name in sorted(src_meta.tables):
        if table_name in listed or table_name.startswith("sqlite_"):
            continue
        if _table_has_rows(src_conn, src_meta.tables[table_name]):
            raise RuntimeError(
                f"Source table '{table_name}' contains data but is not included in TABLE_ORDER; "
                "aborting migration to prevent silent data omission."
            )


def _verify_postgres_foreign_keys(dst_conn, dst_meta: MetaData, dst_inspector) -> None:
    """Run deferred-constraint and orphan-reference checks before PostgreSQL commit."""
    if dst_conn.dialect.name != "postgresql":
        return
    dst_conn.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
    for table_name in TABLE_ORDER:
        if table_name not in dst_meta.tables:
            continue
        for fk in dst_inspector.get_foreign_keys(table_name):
            referred_table = fk.get("referred_table")
            constrained_cols = fk.get("constrained_columns") or []
            referred_cols = fk.get("referred_columns") or []
            if (
                not referred_table
                or referred_table not in dst_meta.tables
                or not constrained_cols
                or len(constrained_cols) != len(referred_cols)
            ):
                continue
            not_null_clause = " AND ".join(f'c."{c}" IS NOT NULL' for c in constrained_cols)
            join_clause = " AND ".join(
                f'p."{r}" = c."{c}"' for c, r in zip(constrained_cols, referred_cols)
            )
            orphan = dst_conn.execute(
                text(
                    f'SELECT 1 FROM "{table_name}" c '
                    f'WHERE {not_null_clause} '
                    f'AND NOT EXISTS (SELECT 1 FROM "{referred_table}" p WHERE {join_clause}) '
                    f'LIMIT 1'
                )
            ).first()
            if orphan is not None:
                raise RuntimeError(
                    f"Foreign-key integrity violation in '{table_name}' "
                    f"({', '.join(constrained_cols)}) referencing '{referred_table}'."
                )


def _verify_post_migration(
    src_conn,
    dst_conn,
    src_meta: MetaData,
    dst_meta: MetaData,
    counts: dict,
    dst_inspector,
) -> None:
    """Verify migrated row counts and PostgreSQL foreign-key integrity before commit."""
    for table_name in TABLE_ORDER:
        if table_name not in src_meta.tables:
            continue
        if table_name not in dst_meta.tables:
            raise RuntimeError(
                f"Source table '{table_name}' is missing from destination database."
            )
        src_count = int(
            src_conn.execute(
                select(func.count()).select_from(src_meta.tables[table_name])
            ).scalar_one()
        )
        dst_count = int(
            dst_conn.execute(
                select(func.count()).select_from(dst_meta.tables[table_name])
            ).scalar_one()
        )
        if dst_count != src_count or dst_count != counts.get(table_name, 0):
            raise RuntimeError(
                f"Post-migration row count mismatch for table '{table_name}': "
                f"source={src_count}, destination={dst_count}, recorded={counts.get(table_name, 0)}."
            )
    _verify_postgres_foreign_keys(dst_conn, dst_meta, dst_inspector)


def _sync_postgres_id_sequence(dst_conn, table_name: str) -> None:
    """Reset PostgreSQL sequence for `id` only when the column is sequence-backed."""
    seq_name = dst_conn.execute(
        text("SELECT pg_get_serial_sequence(:table_ref, 'id')"),
        {"table_ref": f'"{table_name}"'},
    ).scalar()
    if not seq_name:
        return
    max_id = dst_conn.execute(text(f'SELECT MAX(id) FROM "{table_name}"')).scalar()
    if max_id is not None and int(max_id) > 0:
        dst_conn.execute(
            text("SELECT setval(CAST(:seq_name AS regclass), :val, :is_called)"),
            {"seq_name": seq_name, "val": int(max_id), "is_called": True},
        )
    else:
        dst_conn.execute(
            text("SELECT setval(CAST(:seq_name AS regclass), :val, :is_called)"),
            {"seq_name": seq_name, "val": 1, "is_called": False},
        )


def migrate_database(sqlite_path: str, postgres_url: str, dry_run: bool = False) -> dict:
    """Copy all records from SQLite to PostgreSQL without losing ownership or IDs."""
    if not os.path.exists(sqlite_path):
        raise FileNotFoundError(f"SQLite database not found: {sqlite_path}")

    sqlite_url = f"sqlite:///{os.path.abspath(sqlite_path)}"
    target_url = normalize_database_url(postgres_url)

    counts = {}
    src_engine = None
    pre_dst_engine = None
    dst_engine = None
    target_app = None
    primary_exc: BaseException | None = None

    try:
        src_engine = create_engine(sqlite_url)
        src_meta = MetaData()
        src_meta.reflect(bind=src_engine)

        if dry_run:
            with src_engine.connect() as src_conn:
                for table_name in TABLE_ORDER:
                    if table_name in src_meta.tables:
                        row_count = src_conn.execute(
                            select(func.count()).select_from(src_meta.tables[table_name])
                        ).scalar_one()
                        counts[table_name] = int(row_count)
                    else:
                        counts[table_name] = 0
            return counts

        # Ensure destination has no existing data before create_app() runs ensure_schema()
        pre_dst_engine = create_engine(target_url)
        _verify_destination_empty_pre_init(pre_dst_engine)
        pre_dst_engine.dispose()
        pre_dst_engine = None

        # Ensure target schema exists without seeding default plans, then clean up its engine
        target_app = create_app(
            {"SQLALCHEMY_DATABASE_URI": target_url, "SKIP_PLAN_SEEDING": True}
        )
        _cleanup_flask_app(target_app)
        target_app = None

        dst_engine = create_engine(target_url)
        with src_engine.connect() as src_conn, dst_engine.begin() as dst_conn:
            dst_meta = MetaData()
            dst_meta.reflect(bind=dst_conn)
            dst_inspector = inspect(dst_conn)

            _lock_destination_tables(dst_conn, dst_meta)
            _verify_destination_empty_in_tx(dst_conn, dst_meta)
            _verify_no_unlisted_source_tables_with_data(src_conn, src_meta)

            for table_name in TABLE_ORDER:
                if table_name not in src_meta.tables:
                    counts[table_name] = 0
                    continue
                if table_name not in dst_meta.tables:
                    raise RuntimeError(
                        f"Source table '{table_name}' is missing from destination database; "
                        "aborting migration to prevent silent table omission."
                    )

                src_table = src_meta.tables[table_name]
                dst_table = dst_meta.tables[table_name]
                src_cols = {c.name for c in src_table.columns}
                dst_cols = {c["name"] for c in dst_inspector.get_columns(table_name)}
                missing_cols = sorted(src_cols - dst_cols)
                if missing_cols:
                    raise RuntimeError(
                        f"Destination table '{table_name}' is missing source column(s): "
                        f"{', '.join(missing_cols)}"
                    )

                rows = src_conn.execute(src_table.select()).mappings().all()
                if not rows:
                    counts[table_name] = 0
                    continue

                payload = [dict(row) for row in rows]
                dst_conn.execute(dst_table.insert(), payload)
                counts[table_name] = len(payload)

                if dst_engine.dialect.name == "postgresql" and "id" in dst_cols:
                    _sync_postgres_id_sequence(dst_conn, table_name)

            _verify_post_migration(
                src_conn, dst_conn, src_meta, dst_meta, counts, dst_inspector
            )

        return counts
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        cleanup_exc: BaseException | None = None
        if target_app is not None:
            try:
                _cleanup_flask_app(target_app)
            except BaseException as exc:
                cleanup_exc = exc
        for engine in (dst_engine, pre_dst_engine, src_engine):
            if engine is not None:
                try:
                    engine.dispose()
                except BaseException as exc:
                    if cleanup_exc is None:
                        cleanup_exc = exc
        if primary_exc is None and cleanup_exc is not None:
            raise cleanup_exc


def main():
    parser = argparse.ArgumentParser(description="Migrate SQLite data to PostgreSQL.")
    parser.add_argument("--sqlite", required=True, help="Path to source SQLite DB file")
    parser.add_argument("--postgres", required=True, help="Target PostgreSQL DATABASE_URL")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect source tables and row counts without writing to target",
    )
    args = parser.parse_args()

    result = migrate_database(args.sqlite, args.postgres, dry_run=args.dry_run)
    mode = "DRY RUN" if args.dry_run else "MIGRATION COMPLETE"
    print(f"=== {mode} ===")
    for table, count in result.items():
        print(f"  {table}: {count} row(s)")


if __name__ == "__main__":
    main()
