"""Automated database backup CLI supporting SQLite (online backup API) and PostgreSQL.

Usage:
    python scripts/backup_db.py --sqlite instance/database.db --out backups --keep 14
    python scripts/backup_db.py --postgres "$DATABASE_URL" --out backups --keep 14
"""

import argparse
import os
import sys

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from services.backup_ops import create_postgres_backup, create_sqlite_backup  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="Create verified database backup.")
    parser.add_argument("--sqlite", default="", help="Path to SQLite database file")
    parser.add_argument("--postgres", default="", help="PostgreSQL connection URI")
    parser.add_argument("--out", default="backups", help="Backup destination folder")
    parser.add_argument("--keep", type=int, default=14, help="Retention count")
    args = parser.parse_args()

    if args.postgres:
        meta = create_postgres_backup(args.postgres, args.out, keep=args.keep)
    else:
        sqlite_path = args.sqlite or os.path.join(ROOT_DIR, "instance", "database.db")
        meta = create_sqlite_backup(sqlite_path, args.out, keep=args.keep)

    print("Backup created and verified:")
    for k, v in meta.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
