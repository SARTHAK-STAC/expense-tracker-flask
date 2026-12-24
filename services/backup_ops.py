from datetime import datetime, timezone
import hashlib
import json
import os
import sqlite3
import subprocess


def compute_sha256(file_path: str) -> str:
    """Compute SHA-256 hex digest for a backup artifact."""
    h = hashlib.sha256()
    with open(file_path, "rb") as handle:
        while chunk := handle.read(65536):
            h.update(chunk)
    return h.hexdigest()


def prune_old_backups(backup_dir: str, keep: int = 14) -> list[str]:
    """Delete oldest backup files (and companion sidecars) beyond keep count."""
    if keep <= 0 or not os.path.isdir(backup_dir):
        return []
    candidates = []
    for fname in os.listdir(backup_dir):
        if fname.endswith((".db", ".sql", ".dump")):
            full = os.path.join(backup_dir, fname)
            if os.path.isfile(full):
                candidates.append((os.path.getmtime(full), full))
    candidates.sort(key=lambda x: x[0], reverse=True)
    removed = []
    for _, path in candidates[keep:]:
        for ext in ("", ".sha256", ".meta.json"):
            side = path + ext
            if os.path.exists(side):
                os.remove(side)
        removed.append(path)
    return removed


def create_sqlite_backup(
    source_sqlite_path: str,
    backup_dir: str,
    keep: int = 14,
) -> dict:
    """Create an atomic online SQLite backup with SHA-256 checksum & integrity check."""
    if not os.path.exists(source_sqlite_path):
        raise FileNotFoundError(f"Source SQLite database not found: {source_sqlite_path}")

    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    out_file = os.path.join(backup_dir, f"backup_{stamp}.db")

    src_conn = sqlite3.connect(source_sqlite_path)
    dst_conn = sqlite3.connect(out_file)
    try:
        src_conn.backup(dst_conn)
        check_row = dst_conn.execute("PRAGMA integrity_check").fetchone()
        integrity_status = check_row[0] if check_row else "unknown"
        if integrity_status != "ok":
            raise RuntimeError(f"Backup failed SQLite integrity check: {integrity_status}")
    finally:
        dst_conn.close()
        src_conn.close()

    digest = compute_sha256(out_file)
    size_bytes = os.path.getsize(out_file)
    with open(out_file + ".sha256", "w", encoding="utf-8") as handle:
        handle.write(f"{digest}  {os.path.basename(out_file)}\n")

    meta = {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dialect": "sqlite",
        "backup_file": os.path.basename(out_file),
        "sha256": digest,
        "size_bytes": size_bytes,
        "integrity_check": "ok",
    }
    with open(out_file + ".meta.json", "w", encoding="utf-8") as handle:
        json.dump(meta, handle, indent=2)

    pruned = prune_old_backups(backup_dir, keep=keep)
    meta["backup_path"] = out_file
    meta["pruned_count"] = len(pruned)
    return meta


def verify_sqlite_backup(backup_path: str) -> tuple[bool, str]:
    """Verify SHA-256 sidecar (if present) and SQLite PRAGMA integrity_check."""
    if not os.path.exists(backup_path):
        return False, f"Backup file not found: {backup_path}"

    sha_side = backup_path + ".sha256"
    if os.path.exists(sha_side):
        with open(sha_side, "r", encoding="utf-8") as handle:
            expected = handle.read().strip().split()[0]
        actual = compute_sha256(backup_path)
        if actual != expected:
            return False, "Checksum mismatch: backup file may be corrupted or tampered."

    conn = sqlite3.connect(backup_path)
    try:
        row = conn.execute("PRAGMA integrity_check").fetchone()
        if not row or row[0] != "ok":
            return False, f"SQLite PRAGMA integrity_check failed: {row}"
    finally:
        conn.close()
    return True, "ok"


def restore_sqlite_backup(backup_path: str, target_sqlite_path: str) -> dict:
    """Verify backup integrity and restore atomically into target SQLite path."""
    ok, reason = verify_sqlite_backup(backup_path)
    if not ok:
        raise RuntimeError(reason)

    parent = os.path.dirname(os.path.abspath(target_sqlite_path))
    if parent:
        os.makedirs(parent, exist_ok=True)

    src = sqlite3.connect(backup_path)
    dst = sqlite3.connect(target_sqlite_path)
    try:
        src.backup(dst)
        check_row = dst.execute("PRAGMA integrity_check").fetchone()
        if not check_row or check_row[0] != "ok":
            raise RuntimeError("Restored target database failed integrity verification.")
        tables = [
            r[0]
            for r in dst.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
    finally:
        dst.close()
        src.close()

    return {
        "restored_to": target_sqlite_path,
        "backup_file": backup_path,
        "integrity_check": "ok",
        "table_count": len(tables),
    }


def create_postgres_backup(database_url: str, backup_dir: str, keep: int = 14) -> dict:
    """Invoke pg_dump for PostgreSQL backup with SHA-256 verification."""
    os.makedirs(backup_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S_%fZ")
    out_file = os.path.join(backup_dir, f"pg_backup_{stamp}.dump")
    subprocess.run(
        ["pg_dump", "--format=custom", f"--dbname={database_url}", f"--file={out_file}"],
        check=True,
        capture_output=True,
        text=True,
    )
    digest = compute_sha256(out_file)
    with open(out_file + ".sha256", "w", encoding="utf-8") as handle:
        handle.write(f"{digest}  {os.path.basename(out_file)}\n")
    pruned = prune_old_backups(backup_dir, keep=keep)
    return {
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dialect": "postgresql",
        "backup_path": out_file,
        "sha256": digest,
        "size_bytes": os.path.getsize(out_file),
        "pruned_count": len(pruned),
    }
