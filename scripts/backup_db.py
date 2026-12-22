"""Safe online SQLite backup, staging copy, and rollback helper (stdlib only).

Uses Python's `sqlite3.Connection.backup()` API so WAL transactions are flushed cleanly
even while Centsibility is running, and removes stale `-wal`/`-shm` sidecar files on restore.

Examples:
    python3 scripts/backup_db.py backup \\
        --src /data/centsibility/app/centsibility.db \\
        --dst /data/centsibility/app/centsibility.db.pre-v2.bak

    python3 scripts/backup_db.py stage \\
        --src /data/centsibility/app/centsibility.db \\
        --staging-dir /data/centsibility-staging

    python3 scripts/backup_db.py restore \\
        --backup /data/centsibility/app/centsibility.db.pre-v2.bak \\
        --dst /data/centsibility/app/centsibility.db
"""

from __future__ import annotations

import argparse
import shutil
import sqlite3
from pathlib import Path


def online_backup(src: Path, dst: Path) -> None:
    """Perform a consistent online SQLite backup from `src` to `dst`."""
    if not src.is_file():
        raise FileNotFoundError(f"Source SQLite DB not found: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_dst = dst.with_suffix(dst.suffix + ".tmp")
    if tmp_dst.exists():
        tmp_dst.unlink()
    with sqlite3.connect(str(src)) as src_conn, sqlite3.connect(str(tmp_dst)) as dst_conn:
        src_conn.backup(dst_conn)
    tmp_dst.replace(dst)


def restore_backup(backup: Path, dst: Path) -> None:
    """Restore a SQLite backup over `dst`, removing stale WAL/SHM sidecar files first.

    Stop the `centsibility` container before running restore.
    """
    if not backup.is_file():
        raise FileNotFoundError(f"Backup file not found: {backup}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(f"{dst}{suffix}")
        if sidecar.exists():
            sidecar.unlink()
    shutil.copy2(backup, dst)


def main() -> None:
    parser = argparse.ArgumentParser(description="Centsibility SQLite backup & rollback tool")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_bak = sub.add_parser("backup", help="Create an online backup of a SQLite database")
    p_bak.add_argument("--src", type=Path, required=True, help="Path to live centsibility.db")
    p_bak.add_argument("--dst", type=Path, required=True, help="Destination .bak path")

    p_stg = sub.add_parser("stage", help="Snapshot live DB into a staging data directory")
    p_stg.add_argument("--src", type=Path, required=True, help="Path to live centsibility.db")
    p_stg.add_argument(
        "--staging-dir",
        type=Path,
        required=True,
        help="Staging root (e.g. /data/centsibility-staging)",
    )

    p_res = sub.add_parser("restore", help="Restore a .bak snapshot over centsibility.db")
    p_res.add_argument("--backup", type=Path, required=True, help="Path to .bak file")
    p_res.add_argument("--dst", type=Path, required=True, help="Target centsibility.db path")

    args = parser.parse_args()
    if args.cmd == "backup":
        online_backup(args.src, args.dst)
        print(f"Backed up {args.src} -> {args.dst}")
    elif args.cmd == "stage":
        target_db = args.staging_dir / "app" / "centsibility.db"
        online_backup(args.src, target_db)
        print(f"Staged copy {args.src} -> {target_db}")
    elif args.cmd == "restore":
        restore_backup(args.backup, args.dst)
        print(f"Restored {args.backup} -> {args.dst}")


if __name__ == "__main__":
    main()
