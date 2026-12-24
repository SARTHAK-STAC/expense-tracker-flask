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

from sqlalchemy import create_engine, inspect, MetaData, text

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from app import create_app  # noqa: E402
from config import normalize_database_url  # noqa: E402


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
)


def migrate_database(sqlite_path: str, postgres_url: str, dry_run: bool = False) -> dict:
    """Copy all records from SQLite to PostgreSQL without losing ownership or IDs."""
    if not os.path.exists(sqlite_path):
        raise FileNotFoundError(f"SQLite database not found: {sqlite_path}")

    sqlite_url = f"sqlite:///{os.path.abspath(sqlite_path)}"
    target_url = normalize_database_url(postgres_url)

    src_engine = create_engine(sqlite_url)
    src_meta = MetaData()
    src_meta.reflect(bind=src_engine)

    counts = {}

    if dry_run:
        with src_engine.connect() as src_conn:
            for table_name in TABLE_ORDER:
                if table_name in src_meta.tables:
                    rows = src_conn.execute(src_meta.tables[table_name].select()).fetchall()
                    counts[table_name] = len(rows)
                else:
                    counts[table_name] = 0
        src_engine.dispose()
        return counts

    # Ensure target schema exists using app factory
    target_app = create_app({"SQLALCHEMY_DATABASE_URI": target_url})
    dst_engine = create_engine(target_url)
    dst_meta = MetaData()
    dst_meta.reflect(bind=dst_engine)

    with src_engine.connect() as src_conn, dst_engine.begin() as dst_conn:
        dst_inspector = inspect(dst_engine)
        for table_name in TABLE_ORDER:
            if table_name not in src_meta.tables or table_name not in dst_meta.tables:
                counts[table_name] = 0
                continue

            src_table = src_meta.tables[table_name]
            dst_table = dst_meta.tables[table_name]
            dst_cols = {c["name"] for c in dst_inspector.get_columns(table_name)}

            rows = src_conn.execute(src_table.select()).mappings().all()
            if not rows:
                counts[table_name] = 0
                continue

            # Clear default seeded plans before inserting source plans if migrating plans
            if table_name == "plan":
                dst_conn.execute(dst_table.delete())

            payload = [
                {k: v for k, v in dict(row).items() if k in dst_cols}
                for row in rows
            ]
            dst_conn.execute(dst_table.insert(), payload)
            counts[table_name] = len(payload)

            if dst_engine.dialect.name == "postgresql" and "id" in dst_cols:
                dst_conn.execute(
                    text(
                        f"SELECT setval(pg_get_serial_sequence('\"{table_name}\"', 'id'), "
                        f'COALESCE((SELECT MAX(id) FROM "{table_name}"), 1), true)'
                    )
                )

    src_engine.dispose()
    dst_engine.dispose()
    with target_app.app_context():
        pass
    return counts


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
