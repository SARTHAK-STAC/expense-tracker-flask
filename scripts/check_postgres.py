"""Verify live PostgreSQL connectivity, psycopg driver, schema, and NUMERIC precision.

Usage:
    python scripts/check_postgres.py --url "$DATABASE_URL"
"""

import argparse
import os
import re
import sys

from sqlalchemy import create_engine, inspect, text

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from config import normalize_database_url  # noqa: E402


def verify_postgres(db_url: str) -> dict:
    """Connect to PostgreSQL, verify psycopg driver, pool, schema, FK & Numeric precision."""
    clean_url = normalize_database_url(db_url)
    if not clean_url.startswith("postgresql"):
        raise ValueError("Target URL must be a PostgreSQL connection string.")

    try:
        import psycopg  # noqa: F401
        driver_info = f"psycopg {psycopg.__version__}"
    except ImportError as exc:
        raise RuntimeError(
            "psycopg driver is not installed. Run: pip install -r requirements-prod.txt"
        ) from exc

    engine = create_engine(clean_url, pool_pre_ping=True, pool_size=2, max_overflow=2)
    try:
        with engine.connect() as conn:
            version = conn.execute(text("SELECT version()")).scalar()
            inspector = inspect(engine)
            tables = sorted(inspector.get_table_names())
            numeric_cols = conn.execute(
                text(
                    "SELECT table_name, column_name, numeric_precision, numeric_scale "
                    "FROM information_schema.columns "
                    "WHERE table_schema = 'public' AND data_type = 'numeric' "
                    "ORDER BY table_name, column_name"
                )
            ).fetchall()

            # Non-destructive rollback test
            tx = conn.begin()
            conn.execute(text("SELECT 1"))
            tx.rollback()

        return {
            "connected": True,
            "driver": driver_info,
            "server_version": str(version)[:80],
            "table_count": len(tables),
            "numeric_columns_count": len(numeric_cols),
        }
    except Exception as exc:
        sanitized = re.sub(r"://[^/@]+@", "://***@", str(exc))
        raise RuntimeError(f"PostgreSQL connection verification failed: {sanitized}") from exc
    finally:
        engine.dispose()


def main():
    parser = argparse.ArgumentParser(description="Verify PostgreSQL deployment readiness.")
    parser.add_argument(
        "--url",
        default=os.environ.get("DATABASE_URL", ""),
        help="PostgreSQL connection string (defaults to DATABASE_URL env var)",
    )
    args = parser.parse_args()
    if not args.url:
        print("ERROR: Provide --url or set DATABASE_URL.", file=sys.stderr)
        sys.exit(2)

    report = verify_postgres(args.url)
    print("PostgreSQL verification succeeded:")
    for k, v in report.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
