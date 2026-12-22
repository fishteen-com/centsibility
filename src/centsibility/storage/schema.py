"""SQLite schema DDL, connection lifecycle, migrations, and shared SQL helpers."""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

SCHEMA_VERSION = "2"

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS app_auth (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ui_preferences (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profile_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    owner_id TEXT NOT NULL,
    tax_bucket TEXT NOT NULL,
    balance_usd TEXT NOT NULL,
    lot_selection_strategy TEXT NOT NULL,
    ca_treasury_exempt_pct TEXT NOT NULL,
    dividend_yield TEXT NOT NULL,
    qualified_dividend_ratio TEXT NOT NULL,
    rule_of_55_eligible INTEGER NOT NULL,
    original_contributions_usd TEXT NOT NULL,
    ca_hsa_cost_basis_usd TEXT NOT NULL,
    annual_turnover_gain_rate TEXT NOT NULL,
    unreimbursed_medical_receipts_usd TEXT NOT NULL,
    asset_class_weights_json TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    is_closed INTEGER NOT NULL DEFAULT 0,
    last_synced_at TEXT,
    last_synced_source TEXT NOT NULL DEFAULT 'manual',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS roth_conversion_cohorts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    tax_year INTEGER NOT NULL,
    taxable_converted_usd TEXT NOT NULL,
    nontaxable_converted_usd TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tax_lots (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    lot_number TEXT,
    acquired_date TEXT NOT NULL,
    quantity TEXT NOT NULL,
    cost_basis_usd TEXT NOT NULL,
    current_price_usd TEXT,
    current_value_usd TEXT NOT NULL,
    dividend_yield TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_positions (
    id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
    symbol TEXT NOT NULL,
    quantity TEXT NOT NULL,
    current_price_usd TEXT,
    current_value_usd TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spending_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    mode TEXT NOT NULL,
    monthly_essential_usd TEXT NOT NULL,
    monthly_healthcare_usd TEXT NOT NULL,
    monthly_discretionary_usd TEXT NOT NULL,
    monthly_ends_at_retirement_usd TEXT NOT NULL,
    ends_on_date_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS spending_items (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    behavior TEXT NOT NULL,
    amount_usd TEXT NOT NULL,
    period TEXT NOT NULL,
    inflation_curve TEXT NOT NULL,
    end_date TEXT,
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS recorded_sales (
    nonce TEXT PRIMARY KEY,
    cash_account_id TEXT NOT NULL,
    net_cash_usd TEXT NOT NULL,
    lots_deleted INTEGER NOT NULL,
    lots_trimmed INTEGER NOT NULL,
    recorded_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bank_transactions (
    id TEXT PRIMARY KEY,
    parent_tx_id TEXT REFERENCES bank_transactions(id) ON DELETE CASCADE,
    is_split_parent INTEGER NOT NULL DEFAULT 0,
    tax_year INTEGER NOT NULL,
    source_bank TEXT NOT NULL,
    account_name TEXT NOT NULL,
    account_kind TEXT NOT NULL DEFAULT 'bank',
    tx_date TEXT NOT NULL,
    description TEXT NOT NULL,
    issuer_category TEXT NOT NULL DEFAULT '',
    deposits_usd TEXT NOT NULL DEFAULT '0.00',
    deposit_type TEXT NOT NULL DEFAULT '',
    eligible_deposit TEXT NOT NULL DEFAULT '',
    withdrawals_usd TEXT NOT NULL DEFAULT '0.00',
    expense_type TEXT NOT NULL DEFAULT '',
    eligible_expense TEXT NOT NULL DEFAULT 'Unreviewed',
    is_refund_offset INTEGER NOT NULL DEFAULT 0,
    double_count_status TEXT NOT NULL DEFAULT '',
    comments TEXT NOT NULL DEFAULT '',
    import_fingerprint TEXT,
    rule_id TEXT,
    is_manual_override INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_bank_tx_fingerprint
    ON bank_transactions(import_fingerprint)
    WHERE import_fingerprint IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_bank_tx_year_bank
    ON bank_transactions(tax_year, source_bank, tx_date);

CREATE INDEX IF NOT EXISTS idx_bank_tx_year_elig_type
    ON bank_transactions(tax_year, eligible_expense, expense_type);

CREATE INDEX IF NOT EXISTS idx_bank_tx_parent
    ON bank_transactions(parent_tx_id);

CREATE TABLE IF NOT EXISTS categorization_rules (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 100,
    source_bank TEXT,
    account_kind TEXT,
    direction TEXT NOT NULL DEFAULT 'both',
    match_mode TEXT NOT NULL DEFAULT 'contains',
    pattern TEXT NOT NULL,
    match_issuer_category INTEGER NOT NULL DEFAULT 0,
    min_amount_usd TEXT,
    max_amount_usd TEXT,
    expense_type TEXT,
    eligible_expense TEXT,
    deposit_type TEXT,
    eligible_deposit TEXT,
    is_cc_autopay_rule INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS annual_reconciliation_items (
    id TEXT PRIMARY KEY,
    tax_year INTEGER NOT NULL,
    label TEXT NOT NULL,
    bucket_kind TEXT NOT NULL DEFAULT 'category',
    source_mode TEXT NOT NULL DEFAULT 'manual',
    linked_expense_type TEXT,
    annual_amount_usd TEXT NOT NULL DEFAULT '0.00',
    notes TEXT NOT NULL DEFAULT '',
    sort_order INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS expense_category_groups (
    expense_type_key TEXT PRIMARY KEY,
    expense_type_label TEXT NOT NULL,
    parent_group TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS expense_categories (
    category_key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    parent_key TEXT,
    default_bucket TEXT,
    is_hidden INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS travel_trips (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_travel_trips_dates
    ON travel_trips(start_date, end_date);

CREATE TABLE IF NOT EXISTS trip_dismissed_txs (
    trip_id TEXT NOT NULL REFERENCES travel_trips(id) ON DELETE CASCADE,
    tx_id TEXT NOT NULL,
    dismissed_at TEXT NOT NULL,
    PRIMARY KEY (trip_id, tx_id)
);

CREATE TABLE IF NOT EXISTS recurring_dismissed_merchants (
    merchant_key TEXT PRIMARY KEY,
    merchant_label TEXT NOT NULL,
    dismissed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS monthly_budget_targets (
    category_key TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    monthly_target_usd TEXT NOT NULL DEFAULT '0.00',
    rollover_enabled INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS statement_reconciliations (
    id TEXT PRIMARY KEY,
    tax_year INTEGER NOT NULL,
    month INTEGER NOT NULL,
    source_bank TEXT NOT NULL,
    account_name TEXT NOT NULL,
    statement_ending_balance_usd TEXT NOT NULL DEFAULT '0.00',
    notes TEXT NOT NULL DEFAULT '',
    reconciled_at TEXT NOT NULL,
    UNIQUE(tax_year, month, source_bank, account_name)
);
"""

_SQL_IN_CHUNK_SIZE = 500

_TX_SORT_COLUMNS: dict[str, tuple[str, str]] = {
    "date": ("tx_date ASC, id ASC", "tx_date DESC, id DESC"),
    "account": (
        "LOWER(account_name) ASC, LOWER(source_bank) ASC, tx_date DESC, id DESC",
        "LOWER(account_name) DESC, LOWER(source_bank) DESC, tx_date DESC, id DESC",
    ),
    "description": (
        "LOWER(description) ASC, tx_date DESC, id DESC",
        "LOWER(description) DESC, tx_date DESC, id DESC",
    ),
    "amount": (
        "(CASE WHEN CAST(deposits_usd AS REAL) > 0 THEN CAST(deposits_usd AS REAL) "
        "ELSE -CAST(withdrawals_usd AS REAL) END) ASC, tx_date DESC, id DESC",
        "(CASE WHEN CAST(deposits_usd AS REAL) > 0 THEN CAST(deposits_usd AS REAL) "
        "ELSE -CAST(withdrawals_usd AS REAL) END) DESC, tx_date DESC, id DESC",
    ),
    "expense_type": (
        "LOWER(expense_type) ASC, tx_date DESC, id DESC",
        "LOWER(expense_type) DESC, tx_date DESC, id DESC",
    ),
    "eligible": (
        "LOWER(eligible_expense) ASC, tx_date DESC, id DESC",
        "LOWER(eligible_expense) DESC, tx_date DESC, id DESC",
    ),
    "comments": (
        "LOWER(comments) ASC, tx_date DESC, id DESC",
        "LOWER(comments) DESC, tx_date DESC, id DESC",
    ),
}


def default_db_path() -> Path:
    """Resolve the SQLite database path from `CENTSIBILITY_DB_PATH` (default `/data/app/...`)."""
    raw = os.environ.get("CENTSIBILITY_DB_PATH")
    return Path(raw or "/data/app/centsibility.db")


def resolve_tx_sort_clause(sort_by: str = "date", sort_dir: str = "desc") -> tuple[str, str, str]:
    """Validate and resolve a whitelisted SQL ORDER BY clause for bank_transactions."""
    col = sort_by.strip().lower() if sort_by else "date"
    if col not in _TX_SORT_COLUMNS:
        col = "date"
    direction = sort_dir.strip().lower() if sort_dir else "desc"
    if direction not in {"asc", "desc"}:
        direction = "desc"
    asc_sql, desc_sql = _TX_SORT_COLUMNS[col]
    return col, direction, (asc_sql if direction == "asc" else desc_sql)


def _chunked(items: list[str], size: int = _SQL_IN_CHUNK_SIZE) -> Iterator[list[str]]:
    for idx in range(0, len(items), size):
        yield items[idx : idx + size]


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class SqliteConnectionBase:
    """Base SQLite connection manager, idempotent schema initializer, and health/cache metadata."""

    _init_lock: threading.RLock = threading.RLock()
    _initialized_dbs: dict[str, tuple[int, int]] = {}

    def __init__(self, db_path: Path | None = None) -> None:
        self.db_path = db_path or default_db_path()

    @staticmethod
    def _escape_like(value: str) -> str:
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @staticmethod
    def _norm_category_key(raw: str) -> str:
        return " ".join(raw.strip().lower().split())

    def _db_file_identity(self) -> tuple[str, tuple[int, int] | None]:
        resolved = str(self.db_path.resolve())
        try:
            st = self.db_path.stat()
        except OSError:
            return (resolved, None)
        return (resolved, (st.st_dev, st.st_ino))

    def _ensure_initialized(self) -> None:
        """Run `init_db()` once per `(resolved_path, device, inode)` in this process."""
        resolved, ident = self._db_file_identity()
        if ident is not None and self._initialized_dbs.get(resolved) == ident:
            return
        with self._init_lock:
            resolved, ident = self._db_file_identity()
            if ident is not None and self._initialized_dbs.get(resolved) == ident:
                return
            self.init_db()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        """Create schema tables if they do not exist and apply ordered migrations."""
        with self._connect() as conn:
            conn.executescript(_SCHEMA_SQL)
            conn.execute(
                "INSERT OR IGNORE INTO schema_meta (key, value) VALUES (?, ?)",
                ("schema_version", "1"),
            )
            self._run_migrations(conn)
            self._normalize_legacy_data(conn)
            conn.execute(
                "INSERT OR REPLACE INTO schema_meta (key, value) VALUES (?, ?)",
                ("schema_version", SCHEMA_VERSION),
            )
        resolved, ident = self._db_file_identity()
        if ident is not None:
            with self._init_lock:
                self._initialized_dbs[resolved] = ident

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        cols = {
            str(r["name"]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()  # noqa: S608
        }
        if column not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")  # noqa: S608

    def _run_migrations(self, conn: sqlite3.Connection) -> None:
        """Apply ordered, forward-only SQLite migrations recorded in `schema_migrations`."""
        applied = {
            int(r["version"])
            for r in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        migrations: list[tuple[int, str, Callable[[sqlite3.Connection], None]]] = [
            (2, "add_app_auth_and_oss_v2_schema", self._migrate_v2_oss_schema),
            (3, "add_legacy_columns_and_account_sync_fields", self._migrate_v3_columns),
        ]
        for version, name, fn in migrations:
            if version in applied:
                continue
            fn(conn)
            conn.execute(
                "INSERT INTO schema_migrations (version, name, applied_at) VALUES (?, ?, ?)",
                (version, name, _utc_now_iso()),
            )

    @staticmethod
    def _migrate_v2_oss_schema(conn: sqlite3.Connection) -> None:
        """v2 migration: ensure app_auth table exists for first-run passphrase & session secret."""
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS app_auth (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

    @classmethod
    def _migrate_v3_columns(cls, conn: sqlite3.Connection) -> None:
        """v3 migration: ensure all incremental columns exist on upgraded databases."""
        column_specs = (
            ("tax_lots", "lot_number", "TEXT"),
            ("tax_lots", "dividend_yield", "TEXT"),
            ("categorization_rules", "min_amount_usd", "TEXT"),
            ("categorization_rules", "max_amount_usd", "TEXT"),
            ("categorization_rules", "set_merchant", "TEXT"),
            ("categorization_rules", "add_tags", "TEXT NOT NULL DEFAULT ''"),
            ("categorization_rules", "split_spec_json", "TEXT NOT NULL DEFAULT ''"),
            ("bank_transactions", "display_merchant", "TEXT NOT NULL DEFAULT ''"),
            ("bank_transactions", "tags", "TEXT NOT NULL DEFAULT ''"),
            ("accounts", "is_closed", "INTEGER NOT NULL DEFAULT 0"),
            ("accounts", "last_synced_at", "TEXT"),
            ("accounts", "last_synced_source", "TEXT NOT NULL DEFAULT 'manual'"),
        )
        for table, column, ddl in column_specs:
            cls._ensure_column(conn, table, column, ddl)
        conn.execute(
            "UPDATE accounts SET last_synced_at = updated_at WHERE last_synced_at IS NULL"
        )

    def _normalize_legacy_data(self, conn: sqlite3.Connection) -> None:
        """Idempotently normalize legacy Yes/No buckets, TP Payment labels, and category groups."""
        conn.execute(
            "UPDATE accounts SET last_synced_at = updated_at WHERE last_synced_at IS NULL"
        )
        fixed_cats = (
            "'groceries','housing','utilities + insurance','healthcare',"
            "'home maintenance','car maintenance','home services','pet care','gas / auto'"
        )
        conn.execute(
            "UPDATE bank_transactions SET eligible_expense = 'Excluded' "
            "WHERE eligible_expense = 'No'"
        )
        conn.execute(
            f"UPDATE bank_transactions SET eligible_expense = 'Fixed' "  # noqa: S608
            f"WHERE eligible_expense = 'Yes' AND LOWER(TRIM(expense_type)) IN ({fixed_cats})"
        )
        conn.execute(
            "UPDATE bank_transactions SET eligible_expense = 'Discretionary' "
            "WHERE eligible_expense = 'Yes'"
        )
        conn.execute(
            "UPDATE categorization_rules SET eligible_expense = 'Excluded' "
            "WHERE eligible_expense = 'No'"
        )
        conn.execute(
            f"UPDATE categorization_rules SET eligible_expense = 'Fixed' "  # noqa: S608
            "WHERE eligible_expense = 'Yes' "
            f"AND LOWER(TRIM(COALESCE(expense_type, ''))) IN ({fixed_cats})"
        )
        conn.execute(
            "UPDATE categorization_rules SET eligible_expense = 'Discretionary' "
            "WHERE eligible_expense = 'Yes'"
        )
        conn.execute(
            "UPDATE categorization_rules SET eligible_expense = 'Unreviewed' "
            "WHERE is_cc_autopay_rule = 1 AND eligible_expense = 'Discretionary' "
            "AND name LIKE '%(Checking)'"
        )
        conn.execute(
            "UPDATE bank_transactions SET expense_type = '3P Payment' "
            "WHERE LOWER(TRIM(expense_type)) = 'tp payment'"
        )
        conn.execute(
            "UPDATE categorization_rules SET expense_type = '3P Payment' "
            "WHERE LOWER(TRIM(COALESCE(expense_type, ''))) = 'tp payment'"
        )
        conn.execute(
            "UPDATE annual_reconciliation_items SET linked_expense_type = '3P Payment' "
            "WHERE LOWER(TRIM(COALESCE(linked_expense_type, ''))) = 'tp payment'"
        )
        legacy_groups = conn.execute(
            "SELECT expense_type_key, expense_type_label, parent_group, updated_at "
            "FROM expense_category_groups"
        ).fetchall()
        if legacy_groups:
            for lg in legacy_groups:
                ckey = self._norm_category_key(str(lg["expense_type_key"]))
                clabel = " ".join(str(lg["expense_type_label"]).strip().split()) or ckey
                pg_label = " ".join(str(lg["parent_group"]).strip().split())
                pkey = self._norm_category_key(pg_label) if pg_label else ""
                ts = str(lg["updated_at"]) or _utc_now_iso()
                if ckey:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO expense_categories (
                            category_key, name, parent_key,
                            default_bucket, is_hidden, updated_at
                        ) VALUES (?, ?, ?, NULL, 0, ?)
                        """,
                        (ckey, clabel, pkey, ts),
                    )
                if pkey and pg_label:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO expense_categories (
                            category_key, name, parent_key,
                            default_bucket, is_hidden, updated_at
                        ) VALUES (?, ?, NULL, NULL, 0, ?)
                        """,
                        (pkey, pg_label, ts),
                    )
            conn.execute("DELETE FROM expense_category_groups")

    def get_auth_value(self, key: str) -> str | None:
        """Read a persisted auth setting (e.g., first-run passphrase hash or session secret)."""
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM app_auth WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else None

    def set_auth_value(self, key: str, value: str) -> None:
        """Persist an auth setting in SQLite."""
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO app_auth (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, _utc_now_iso()),
            )

    def get_ui_preference(self, key: str) -> str | None:
        """Read a persisted UI preference value from SQLite."""
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT value FROM ui_preferences WHERE key = ?", (key,)
            ).fetchone()
            return str(row["value"]) if row is not None else None

    def set_ui_preference(self, key: str, value: str) -> None:
        """Persist a UI preference value in SQLite."""
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO ui_preferences (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value, _utc_now_iso()),
            )

    def is_demo_mode(self) -> bool:
        """Return True when the database currently holds synthetic sample/demo data."""
        return self.get_ui_preference("is_demo_data") == "true"

    def set_demo_mode(self, enabled: bool) -> None:
        """Mark whether the database currently holds synthetic sample/demo data."""
        self.set_ui_preference("is_demo_data", "true" if enabled else "false")

    def clear_household_data(self) -> None:
        """Wipe all household planning and expense data while preserving auth & schema state."""
        self._ensure_initialized()
        tables = (
            "profile_settings",
            "roth_conversion_cohorts",
            "tax_lots",
            "account_positions",
            "accounts",
            "spending_settings",
            "spending_items",
            "recorded_sales",
            "bank_transactions",
            "categorization_rules",
            "annual_reconciliation_items",
            "expense_category_groups",
            "expense_categories",
            "travel_trips",
            "monthly_budget_targets",
            "statement_reconciliations",
        )
        with self._connect() as conn:
            for table in tables:
                conn.execute(f"DELETE FROM {table}")  # noqa: S608
            conn.execute(
                """
                INSERT INTO ui_preferences (key, value, updated_at)
                VALUES ('is_demo_data', 'false', ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (_utc_now_iso(),),
            )

    def backups_dir(self) -> Path:
        """Directory alongside the SQLite DB where automatic online backups are stored."""
        return self.db_path.parent / "backups"

    def create_online_backup(self, label: str = "manual") -> Path:
        """Create a consistent WAL-safe online SQLite backup and return its path."""
        self._ensure_initialized()
        safe_label = "".join(
            ch if (ch.isalnum() or ch in {"-", "_"}) else "-"
            for ch in label.strip().lower()
        ).strip("-") or "backup"
        bdir = self.backups_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
        dst = bdir / f"{self.db_path.stem}.{safe_label}.{stamp}.db.bak"
        tmp_dst = dst.with_suffix(dst.suffix + ".tmp")
        if tmp_dst.exists():
            tmp_dst.unlink()
        with (
            sqlite3.connect(str(self.db_path), timeout=15.0) as src_conn,
            sqlite3.connect(str(tmp_dst), timeout=15.0) as dst_conn,
        ):
            src_conn.backup(dst_conn)
        tmp_dst.replace(dst)
        return dst

    def list_online_backups(self, *, limit: int = 10) -> list[dict[str, object]]:
        """List recent automatic online SQLite backups, newest first."""
        bdir = self.backups_dir()
        if not bdir.is_dir():
            return []
        entries: list[tuple[float, Path]] = []
        for path in bdir.iterdir():
            if path.is_file() and path.name.endswith(".db.bak"):
                try:
                    entries.append((path.stat().st_mtime, path))
                except OSError:
                    continue
        entries.sort(key=lambda item: (-item[0], item[1].name))
        result: list[dict[str, object]] = []
        for mtime, path in entries[: max(1, limit)]:
            try:
                size_bytes = path.stat().st_size
            except OSError:
                size_bytes = 0
            result.append(
                {
                    "filename": path.name,
                    "size_kb": round(size_bytes / 1024.0, 1),
                    "created_utc": datetime.fromtimestamp(mtime, tz=UTC).strftime(
                        "%Y-%m-%d %H:%M:%S UTC"
                    ),
                }
            )
        return result

    def restore_online_backup(self, filename: str) -> Path:
        """Atomically restore an automatic backup into the live SQLite DB via online backup API."""
        self._ensure_initialized()
        clean_name = Path(filename).name
        if not clean_name or clean_name != filename or not clean_name.endswith(".db.bak"):
            raise ValueError("Invalid backup filename.")
        backup_path = (self.backups_dir() / clean_name).resolve()
        if backup_path.parent != self.backups_dir().resolve() or not backup_path.is_file():
            raise FileNotFoundError(f"Backup file not found: {clean_name}")
        with (
            sqlite3.connect(str(backup_path), timeout=15.0) as src_conn,
            sqlite3.connect(str(self.db_path), timeout=15.0) as dst_conn,
        ):
            src_conn.backup(dst_conn)
        return backup_path

    def is_writable(self) -> bool:
        """Check whether the SQLite database path can be initialized/opened for writing."""
        try:
            self._ensure_initialized()
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("ROLLBACK")
            return True
        except OSError:
            return False
        except sqlite3.Error:
            return False

    def latest_updated_at(self) -> str | None:
        """Return the most recent ISO-8601 `updated_at` timestamp across all plan tables."""
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT MAX(ts) AS latest_ts FROM (
                    SELECT MAX(updated_at) AS ts FROM profile_settings
                    UNION ALL SELECT MAX(updated_at) FROM accounts
                    UNION ALL SELECT MAX(updated_at) FROM tax_lots
                    UNION ALL SELECT MAX(updated_at) FROM account_positions
                    UNION ALL SELECT MAX(updated_at) FROM spending_settings
                    UNION ALL SELECT MAX(updated_at) FROM spending_items
                )
                """
            ).fetchone()
            if row is None or row["latest_ts"] is None:
                return None
            return str(row["latest_ts"])

    def state_fingerprint(self) -> str:
        """Fast lightweight fingerprint of current SQLite contents for plan bundle caching."""
        if not self.db_path.is_file():
            return "missing"
        self._ensure_initialized()
        parts: list[str] = []
        with self._connect() as conn:
            for tbl in (
                "profile_settings",
                "accounts",
                "tax_lots",
                "account_positions",
                "spending_settings",
                "spending_items",
            ):
                row = conn.execute(
                    f"SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), '') AS mx FROM {tbl}"  # noqa: S608
                ).fetchone()
                parts.append(f"{tbl}:{row['cnt']}:{row['mx']}")
        st = self.db_path.stat()
        parts.append(f"sz:{st.st_size}:mt:{st.st_mtime_ns}")
        return "|".join(parts)
