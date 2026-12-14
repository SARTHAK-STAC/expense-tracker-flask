"""Verify checksum & integrity and restore a SQLite backup into a target database.

Usage:
    python scripts/restore_db.py --backup backups/backup_20261215T000000Z.db --target instance/restored_test.db
"""

import argparse
import os
import sys

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

from services.backup_ops import restore_sqlite_backup, verify_sqlite_backup  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="Verify and restore a SQLite backup.")
    parser.add_argument("--backup", required=True, help="Path to backup .db file")
    parser.add_argument("--target", default="", help="Target SQLite path to restore into")
    parser.add_argument("--verify-only", action="store_true", help="Only verify integrity")
    args = parser.parse_args()

    ok, msg = verify_sqlite_backup(args.backup)
    if not ok:
        print(f"VERIFICATION FAILED: {msg}", file=sys.stderr)
        sys.exit(1)

    if args.verify_only or not args.target:
        print(f"Backup integrity verified: {args.backup} ({msg})")
        return

    res = restore_sqlite_backup(args.backup, args.target)
    print("Database restored & verified:")
    for k, v in res.items():
        print(f"  {k}: {v}")


if __name__ == "__main__":
    main()
