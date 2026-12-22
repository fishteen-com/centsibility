"""SQLite repository mixin for arbitrary-depth expense categories and group overrides."""

from __future__ import annotations

import sqlite3

from centsibility.storage.models import (
    EligibilityStatus,
    ExpenseCategoryConfig,
    ExpenseCategoryGroupOverride,
)
from centsibility.storage.schema import SqliteConnectionBase, _chunked, _utc_now_iso


class CategoryRepositoryMixin(SqliteConnectionBase):
    """CRUD, cascade renames, merges, hides, and tree queries for `expense_categories`."""

    def list_rule_expense_types(self) -> list[str]:
        """Return distinct non-empty expense_type strings referenced by categorization rules."""
        self._ensure_initialized()
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT expense_type FROM categorization_rules
                WHERE expense_type IS NOT NULL AND TRIM(expense_type) != ''
                ORDER BY expense_type ASC
                """
            ).fetchall()
            return [str(r["expense_type"]) for r in rows]

    @staticmethod
    def _list_expense_categories_tx(
        conn: sqlite3.Connection,
    ) -> dict[str, ExpenseCategoryConfig]:
        rows = conn.execute(
            """
            SELECT category_key, name, parent_key, default_bucket, is_hidden
            FROM expense_categories
            """
        ).fetchall()
        out: dict[str, ExpenseCategoryConfig] = {}
        for r in rows:
            ck = str(r["category_key"])
            raw_bucket = r["default_bucket"]
            bucket_enum: EligibilityStatus | None = None
            if raw_bucket is not None and str(raw_bucket).strip():
                try:
                    bucket_enum = EligibilityStatus(str(raw_bucket).strip())
                except ValueError:
                    bucket_enum = None
            out[ck] = ExpenseCategoryConfig(
                category_key=ck,
                name=str(r["name"]),
                parent_key=None if r["parent_key"] is None else str(r["parent_key"]),
                default_bucket=bucket_enum,
                is_hidden=bool(r["is_hidden"]),
            )
        return out

    def list_expense_categories(self) -> dict[str, ExpenseCategoryConfig]:
        """Return all persisted `ExpenseCategoryConfig` rows keyed by normalized `category_key`."""
        self._ensure_initialized()
        with self._connect() as conn:
            return self._list_expense_categories_tx(conn)

    def get_category_default_buckets(self) -> dict[str, EligibilityStatus]:
        """Return effective `{norm_key: EligibilityStatus}` merging built-in & custom buckets."""
        from centsibility.domain.expenses.taxonomy import CATEGORY_DEFAULT_BUCKET

        merged = dict(CATEGORY_DEFAULT_BUCKET)
        for ck, cfg in self.list_expense_categories().items():
            if not cfg.is_hidden and cfg.default_bucket is not None:
                merged[ck] = cfg.default_bucket
        return merged

    def _get_category_usage_counts_tx(
        self, conn: sqlite3.Connection
    ) -> dict[str, tuple[int, int, int]]:
        tx_counts: dict[str, int] = {}
        rule_counts: dict[str, int] = {}
        recon_counts: dict[str, int] = {}
        for r in conn.execute(
            "SELECT expense_type, COUNT(*) AS cnt FROM bank_transactions "
            "WHERE is_split_parent = 0 AND TRIM(expense_type) != '' "
            "GROUP BY expense_type"
        ).fetchall():
            k = self._norm_category_key(str(r["expense_type"]))
            if k:
                tx_counts[k] = tx_counts.get(k, 0) + int(r["cnt"])
        for r in conn.execute(
            "SELECT expense_type, COUNT(*) AS cnt FROM categorization_rules "
            "WHERE expense_type IS NOT NULL AND TRIM(expense_type) != '' "
            "GROUP BY expense_type"
        ).fetchall():
            k = self._norm_category_key(str(r["expense_type"]))
            if k:
                rule_counts[k] = rule_counts.get(k, 0) + int(r["cnt"])
        for r in conn.execute(
            "SELECT linked_expense_type, COUNT(*) AS cnt FROM annual_reconciliation_items "
            "WHERE linked_expense_type IS NOT NULL AND TRIM(linked_expense_type) != '' "
            "GROUP BY linked_expense_type"
        ).fetchall():
            k = self._norm_category_key(str(r["linked_expense_type"]))
            if k:
                recon_counts[k] = recon_counts.get(k, 0) + int(r["cnt"])
        all_keys = set(tx_counts) | set(rule_counts) | set(recon_counts)
        return {
            k: (tx_counts.get(k, 0), rule_counts.get(k, 0), recon_counts.get(k, 0))
            for k in all_keys
        }

    def get_category_usage_counts(self) -> dict[str, tuple[int, int, int]]:
        """Return `{norm_key: (tx_count, rule_count, recon_count)}` across all tables."""
        self._ensure_initialized()
        with self._connect() as conn:
            return self._get_category_usage_counts_tx(conn)

    def _build_current_tree_maps_tx(
        self, conn: sqlite3.Connection
    ) -> tuple[dict[str, str], dict[str, str], dict[str, ExpenseCategoryConfig]]:
        """Read observed types & configs on `conn` and return `(display_map, parent_map, cfgs)`."""
        from centsibility.domain.expenses.categories import build_category_tree

        tx_types = [
            str(r["expense_type"])
            for r in conn.execute(
                "SELECT DISTINCT expense_type FROM bank_transactions "
                "WHERE expense_type != '' AND is_split_parent = 0 ORDER BY expense_type ASC"
            ).fetchall()
        ]
        rule_types = [
            str(r["expense_type"])
            for r in conn.execute(
                "SELECT DISTINCT expense_type FROM categorization_rules "
                "WHERE expense_type IS NOT NULL AND TRIM(expense_type) != '' "
                "ORDER BY expense_type ASC"
            ).fetchall()
        ]
        configs = self._list_expense_categories_tx(conn)
        _, flat_nodes, _ = build_category_tree([*tx_types, *rule_types], category_configs=configs)
        display_map = {n.key: n.name for n in flat_nodes}
        parent_map = {n.key: n.parent_key for n in flat_nodes}
        return display_map, parent_map, configs

    def _build_current_tree_maps(self) -> tuple[dict[str, str], dict[str, str]]:
        """Return `(display_by_key, parent_by_key)` for all currently active categories."""
        self._ensure_initialized()
        with self._connect() as conn:
            display_map, parent_map, _ = self._build_current_tree_maps_tx(conn)
            return display_map, parent_map

    @staticmethod
    def _upsert_category_parent_tx(
        conn: sqlite3.Connection,
        *,
        category_key: str,
        name: str,
        parent_key: str,
        now: str,
    ) -> None:
        """Upsert a category row setting only its `parent_key` (preserving existing bucket)."""
        conn.execute(
            """
            INSERT INTO expense_categories (
                category_key, name, parent_key, default_bucket, is_hidden, updated_at
            ) VALUES (?, ?, ?, NULL, 0, ?)
            ON CONFLICT(category_key) DO UPDATE SET
                parent_key = excluded.parent_key,
                updated_at = excluded.updated_at
            """,
            (category_key, name, parent_key, now),
        )

    @staticmethod
    def _hide_or_delete_category_tx(
        conn: sqlite3.Connection,
        *,
        category_key: str,
        display_name: str,
        is_builtin: bool,
        now: str,
    ) -> None:
        """Leave a hidden tombstone for built-in categories, or delete custom rows outright."""
        if is_builtin:
            conn.execute(
                """
                INSERT INTO expense_categories (
                    category_key, name, parent_key, default_bucket, is_hidden, updated_at
                ) VALUES (?, ?, NULL, NULL, 1, ?)
                ON CONFLICT(category_key) DO UPDATE SET
                    parent_key = NULL,
                    default_bucket = NULL,
                    is_hidden = 1,
                    updated_at = excluded.updated_at
                """,
                (category_key, display_name, now),
            )
        else:
            conn.execute(
                "DELETE FROM expense_categories WHERE category_key = ?", (category_key,)
            )

    def _cascade_category_reference_rename(
        self,
        conn: sqlite3.Connection,
        *,
        source_key: str,
        target_name: str,
        now: str,
    ) -> tuple[int, int, int]:
        """Rewrite tx, rule, and reconciliation references from `source_key` to `target_name`."""
        tx_ids = [
            str(r["id"])
            for r in conn.execute(
                "SELECT id, expense_type FROM bank_transactions WHERE TRIM(expense_type) != ''"
            ).fetchall()
            if self._norm_category_key(str(r["expense_type"])) == source_key
        ]
        tx_updated = 0
        for chunk in _chunked(tx_ids):
            placeholders = ",".join("?" for _ in chunk)
            cur = conn.execute(
                f"UPDATE bank_transactions SET expense_type = ?, updated_at = ? "  # noqa: S608
                f"WHERE id IN ({placeholders})",
                tuple([target_name, now, *chunk]),
            )
            tx_updated += int(cur.rowcount)

        rule_ids = [
            str(r["id"])
            for r in conn.execute(
                "SELECT id, expense_type FROM categorization_rules "
                "WHERE expense_type IS NOT NULL AND TRIM(expense_type) != ''"
            ).fetchall()
            if self._norm_category_key(str(r["expense_type"])) == source_key
        ]
        rule_updated = 0
        for chunk in _chunked(rule_ids):
            placeholders = ",".join("?" for _ in chunk)
            cur = conn.execute(
                f"UPDATE categorization_rules SET expense_type = ?, updated_at = ? "  # noqa: S608
                f"WHERE id IN ({placeholders})",
                tuple([target_name or None, now, *chunk]),
            )
            rule_updated += int(cur.rowcount)

        recon_ids = [
            str(r["id"])
            for r in conn.execute(
                "SELECT id, linked_expense_type FROM annual_reconciliation_items "
                "WHERE linked_expense_type IS NOT NULL AND TRIM(linked_expense_type) != ''"
            ).fetchall()
            if self._norm_category_key(str(r["linked_expense_type"])) == source_key
        ]
        recon_updated = 0
        for chunk in _chunked(recon_ids):
            placeholders = ",".join("?" for _ in chunk)
            if target_name:
                cur = conn.execute(
                    f"UPDATE annual_reconciliation_items "  # noqa: S608
                    f"SET linked_expense_type = ?, updated_at = ? WHERE id IN ({placeholders})",
                    tuple([target_name, now, *chunk]),
                )
            else:
                cur = conn.execute(
                    f"UPDATE annual_reconciliation_items "  # noqa: S608
                    f"SET linked_expense_type = NULL, source_mode = 'manual', updated_at = ? "
                    f"WHERE id IN ({placeholders})",
                    tuple([now, *chunk]),
                )
            recon_updated += int(cur.rowcount)
        return tx_updated, rule_updated, recon_updated

    def create_expense_category(
        self,
        *,
        name: str,
        parent_key: str = "",
        default_bucket: EligibilityStatus | None = None,
    ) -> ExpenseCategoryConfig:
        """Create a new category node (or unhide a hidden built-in) anywhere in the tree."""
        from centsibility.domain.expenses.categories import validate_category_parent_map

        self._ensure_initialized()
        clean_name = " ".join(name.strip().split())
        if not clean_name:
            raise ValueError("Category name is required.")
        if len(clean_name) > 120:
            raise ValueError("Category name must be 120 characters or fewer.")
        ck = self._norm_category_key(clean_name)
        pk = self._norm_category_key(parent_key) if parent_key.strip() else ""
        if pk == ck:
            raise ValueError("A category cannot be its own parent.")

        now = _utc_now_iso()
        bucket_val = default_bucket.value if default_bucket is not None else None
        with self._connect() as conn:
            display_map, parent_map, _ = self._build_current_tree_maps_tx(conn)
            if ck in display_map:
                raise ValueError(f"Category '{display_map[ck]}' already exists.")
            if pk and pk not in display_map:
                raise ValueError(f"Selected parent category '{parent_key}' does not exist.")

            proposed_parents = dict(parent_map)
            proposed_parents[ck] = pk
            proposed_names = dict(display_map)
            proposed_names[ck] = clean_name
            validate_category_parent_map(proposed_parents, proposed_names)

            conn.execute(
                """
                INSERT INTO expense_categories (
                    category_key, name, parent_key, default_bucket, is_hidden, updated_at
                ) VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(category_key) DO UPDATE SET
                    name = excluded.name,
                    parent_key = excluded.parent_key,
                    default_bucket = excluded.default_bucket,
                    is_hidden = 0,
                    updated_at = excluded.updated_at
                """,
                (ck, clean_name, pk, bucket_val, now),
            )
        return ExpenseCategoryConfig(
            category_key=ck,
            name=clean_name,
            parent_key=pk,
            default_bucket=default_bucket,
            is_hidden=False,
        )

    def save_expense_category_tree(
        self,
        updates: list[tuple[str, str, str, EligibilityStatus | None]],
    ) -> int:
        """Atomically save `(key, name, parent_key, default_bucket)` rows with cycle validation."""
        from centsibility.domain.expenses.categories import validate_category_parent_map
        from centsibility.domain.expenses.taxonomy import (
            BUILTIN_CATEGORY_NAMES,
            default_bucket_for_category,
            default_parent_key_for_category,
        )

        self._ensure_initialized()
        builtin_keys = {self._norm_category_key(b) for b in BUILTIN_CATEGORY_NAMES}
        now = _utc_now_iso()
        saved = 0
        with self._connect() as conn:
            display_map, parent_map, existing_cfgs = self._build_current_tree_maps_tx(conn)
            proposed_parents = dict(parent_map)
            proposed_names = dict(display_map)
            normalized_rows: list[tuple[str, str, str, EligibilityStatus | None]] = []

            for raw_key, raw_name, raw_parent, bucket in updates:
                ck = self._norm_category_key(raw_key)
                clean_name = " ".join(raw_name.strip().split()) or display_map.get(ck, "")
                if not ck or not clean_name:
                    continue
                pk = self._norm_category_key(raw_parent) if raw_parent.strip() else ""
                if pk and pk not in display_map and pk != ck:
                    raise ValueError(f"Parent category '{raw_parent}' not found.")
                proposed_parents[ck] = pk
                proposed_names[ck] = clean_name
                normalized_rows.append((ck, clean_name, pk, bucket))

            validate_category_parent_map(proposed_parents, proposed_names)

            for ck, clean_name, pk, bucket in normalized_rows:
                def_pk = default_parent_key_for_category(clean_name)
                def_b = default_bucket_for_category(clean_name)
                is_builtin = ck in builtin_keys
                store_pk: str | None = None if (is_builtin and pk == def_pk) else pk
                store_bucket: str | None = (
                    None
                    if (bucket is None or (is_builtin and bucket is def_b))
                    else bucket.value
                )
                prev = existing_cfgs.get(ck)
                if (
                    is_builtin
                    and store_pk is None
                    and store_bucket is None
                    and (prev is None or not prev.is_hidden)
                ):
                    conn.execute(
                        "DELETE FROM expense_categories WHERE category_key = ?", (ck,)
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO expense_categories (
                            category_key, name, parent_key, default_bucket, is_hidden, updated_at
                        ) VALUES (?, ?, ?, ?, 0, ?)
                        ON CONFLICT(category_key) DO UPDATE SET
                            name = excluded.name,
                            parent_key = excluded.parent_key,
                            default_bucket = excluded.default_bucket,
                            is_hidden = 0,
                            updated_at = excluded.updated_at
                        """,
                        (ck, clean_name, store_pk, store_bucket, now),
                    )
                    saved += 1
        return saved

    def update_expense_category(
        self,
        *,
        old_key: str,
        new_name: str,
        parent_key: str,
        default_bucket: EligibilityStatus | None,
    ) -> tuple[ExpenseCategoryConfig, int, int, int]:
        """Update a category's name (cascading to txns/rules/recon/children), parent, and bucket."""
        from centsibility.domain.expenses.categories import validate_category_parent_map
        from centsibility.domain.expenses.taxonomy import BUILTIN_CATEGORY_NAMES

        self._ensure_initialized()
        src_key = self._norm_category_key(old_key)
        clean_new_name = " ".join(new_name.strip().split())
        if not src_key:
            raise ValueError("Missing category to update.")
        if not clean_new_name:
            raise ValueError("Category name is required.")
        if len(clean_new_name) > 120:
            raise ValueError("Category name must be 120 characters or fewer.")

        new_key = self._norm_category_key(clean_new_name)
        target_pk = self._norm_category_key(parent_key) if parent_key.strip() else ""
        builtin_keys = {self._norm_category_key(b) for b in BUILTIN_CATEGORY_NAMES}
        now = _utc_now_iso()
        bucket_val = default_bucket.value if default_bucket is not None else None
        tx_upd = rule_upd = recon_upd = 0

        with self._connect() as conn:
            display_map, parent_map, _ = self._build_current_tree_maps_tx(conn)
            if src_key not in display_map:
                raise ValueError("Category not found.")
            if new_key != src_key and new_key in display_map:
                raise ValueError(
                    f"Category '{display_map[new_key]}' already exists. "
                    "Use Merge to combine two existing categories."
                )
            if target_pk in (src_key, new_key):
                raise ValueError("A category cannot be nested under itself.")
            if target_pk and target_pk not in display_map:
                raise ValueError(f"Selected parent category '{parent_key}' does not exist.")

            # Build proposed parent graph after rename + re-parent to verify cycle-freedom
            proposed_parents: dict[str, str] = {}
            proposed_names: dict[str, str] = {}
            children_of_src = [k for k, pk in parent_map.items() if pk == src_key]
            for k, pk in parent_map.items():
                if k == src_key:
                    continue
                proposed_parents[k] = new_key if pk == src_key else pk
                proposed_names[k] = display_map[k]
            proposed_parents[new_key] = target_pk
            proposed_names[new_key] = clean_new_name
            validate_category_parent_map(proposed_parents, proposed_names)

            if clean_new_name != display_map[src_key]:
                tx_upd, rule_upd, recon_upd = self._cascade_category_reference_rename(
                    conn, source_key=src_key, target_name=clean_new_name, now=now
                )

            if new_key != src_key:
                for ck in children_of_src:
                    self._upsert_category_parent_tx(
                        conn, category_key=ck, name=display_map[ck], parent_key=new_key, now=now
                    )
                self._hide_or_delete_category_tx(
                    conn,
                    category_key=src_key,
                    display_name=display_map[src_key],
                    is_builtin=src_key in builtin_keys,
                    now=now,
                )

            conn.execute(
                """
                INSERT INTO expense_categories (
                    category_key, name, parent_key, default_bucket, is_hidden, updated_at
                ) VALUES (?, ?, ?, ?, 0, ?)
                ON CONFLICT(category_key) DO UPDATE SET
                    name = excluded.name,
                    parent_key = excluded.parent_key,
                    default_bucket = excluded.default_bucket,
                    is_hidden = 0,
                    updated_at = excluded.updated_at
                """,
                (new_key, clean_new_name, target_pk, bucket_val, now),
            )

        return (
            ExpenseCategoryConfig(
                category_key=new_key,
                name=clean_new_name,
                parent_key=target_pk,
                default_bucket=default_bucket,
                is_hidden=False,
            ),
            tx_upd,
            rule_upd,
            recon_upd,
        )

    def merge_expense_categories(
        self,
        *,
        source_key: str,
        target_key: str,
    ) -> tuple[int, int, int, int]:
        """Merge `source_key` into `target_key`, updating txns, rules, recon, and child nodes."""
        from centsibility.domain.expenses.taxonomy import BUILTIN_CATEGORY_NAMES

        self._ensure_initialized()
        src = self._norm_category_key(source_key)
        tgt = self._norm_category_key(target_key)
        if not src or not tgt:
            raise ValueError("Both source and target categories are required for merge.")
        if src == tgt:
            raise ValueError("Choose a different target category to merge into.")

        builtin_keys = {self._norm_category_key(b) for b in BUILTIN_CATEGORY_NAMES}
        now = _utc_now_iso()
        reparented_children = 0

        with self._connect() as conn:
            display_map, parent_map, _ = self._build_current_tree_maps_tx(conn)
            if src not in display_map:
                raise ValueError("Source category not found.")
            if tgt not in display_map:
                raise ValueError("Target category not found.")

            target_name = display_map[tgt]
            src_parent = parent_map.get(src, "")
            children_of_src = [k for k, pk in parent_map.items() if pk == src]

            # If target is a descendant of source, hoist target up to source's parent first
            tgt_is_desc = False
            cur = parent_map.get(tgt, "")
            visited = {tgt}
            while cur:
                if cur == src:
                    tgt_is_desc = True
                    break
                if cur in visited:
                    break
                visited.add(cur)
                cur = parent_map.get(cur, "")

            tx_upd, rule_upd, recon_upd = self._cascade_category_reference_rename(
                conn, source_key=src, target_name=target_name, now=now
            )
            if tgt_is_desc:
                self._upsert_category_parent_tx(
                    conn, category_key=tgt, name=target_name, parent_key=src_parent, now=now
                )
            for ck in children_of_src:
                if ck == tgt:
                    continue
                self._upsert_category_parent_tx(
                    conn, category_key=ck, name=display_map[ck], parent_key=tgt, now=now
                )
                reparented_children += 1

            self._hide_or_delete_category_tx(
                conn,
                category_key=src,
                display_name=display_map[src],
                is_builtin=src in builtin_keys,
                now=now,
            )

        return tx_upd, rule_upd, recon_upd, reparented_children

    def delete_expense_category(
        self,
        *,
        source_key: str,
        uncategorize: bool = False,
    ) -> tuple[int, int, int, int]:
        """Delete or hide `source_key`, promoting children to its parent."""
        from centsibility.domain.expenses.taxonomy import BUILTIN_CATEGORY_NAMES

        self._ensure_initialized()
        src = self._norm_category_key(source_key)
        if not src:
            raise ValueError("Missing category to delete.")

        builtin_keys = {self._norm_category_key(b) for b in BUILTIN_CATEGORY_NAMES}
        now = _utc_now_iso()
        tx_upd = rule_upd = recon_upd = 0

        with self._connect() as conn:
            display_map, parent_map, _ = self._build_current_tree_maps_tx(conn)
            if src not in display_map:
                raise ValueError("Category not found.")

            usage = self._get_category_usage_counts_tx(conn).get(src, (0, 0, 0))
            if any(usage) and not uncategorize:
                raise ValueError(
                    f"Category '{display_map[src]}' is referenced by {usage[0]} transaction(s), "
                    f"{usage[1]} rule(s), and {usage[2]} reconciliation item(s). "
                    "Merge it into another category or confirm uncategorizing."
                )

            src_parent = parent_map.get(src, "")
            children_of_src = [k for k, pk in parent_map.items() if pk == src]
            if uncategorize and any(usage):
                tx_upd, rule_upd, recon_upd = self._cascade_category_reference_rename(
                    conn, source_key=src, target_name="", now=now
                )
            for ck in children_of_src:
                self._upsert_category_parent_tx(
                    conn, category_key=ck, name=display_map[ck], parent_key=src_parent, now=now
                )
            self._hide_or_delete_category_tx(
                conn,
                category_key=src,
                display_name=display_map[src],
                is_builtin=src in builtin_keys,
                now=now,
            )

        return tx_upd, rule_upd, recon_upd, len(children_of_src)

    def reset_expense_categories(self) -> int:
        """Reset all category hierarchy, bucket, and hidden customizations to built-in defaults."""
        self._ensure_initialized()
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM expense_categories")
            conn.execute("DELETE FROM expense_category_groups")
            return int(cur.rowcount)

    # ------------------------------------------------------------------
    # Backward-compatible Category Group Override Wrappers
    # ------------------------------------------------------------------

    def list_category_group_overrides(self) -> dict[str, str]:
        """Return user-defined `{normalized_expense_type: parent_group}` (`''` = independent)."""
        from centsibility.domain.expenses.taxonomy import BUILTIN_CATEGORY_NAMES

        self._ensure_initialized()
        configs = self.list_expense_categories()
        builtin_names = {self._norm_category_key(b): b for b in BUILTIN_CATEGORY_NAMES}
        out: dict[str, str] = {}
        for ck, cfg in configs.items():
            if cfg.is_hidden or cfg.parent_key is None:
                continue
            if not cfg.parent_key:
                out[ck] = ""
            else:
                pk = self._norm_category_key(cfg.parent_key)
                if pk in configs and configs[pk].name.strip():
                    out[ck] = configs[pk].name.strip()
                elif pk in builtin_names:
                    out[ck] = builtin_names[pk]
                else:
                    out[ck] = cfg.parent_key
        return out

    def save_category_group_overrides(
        self,
        overrides: list[ExpenseCategoryGroupOverride],
        *,
        remove_keys: set[str] | None = None,
    ) -> int:
        """Atomically upsert custom category-group overrides and prune reverted keys."""
        self._ensure_initialized()
        now = _utc_now_iso()
        saved = 0
        with self._connect() as conn:
            for raw_key in remove_keys or set():
                norm_key = self._norm_category_key(raw_key)
                if norm_key:
                    conn.execute(
                        "UPDATE expense_categories SET parent_key = NULL, updated_at = ? "
                        "WHERE category_key = ?",
                        (now, norm_key),
                    )
                    conn.execute(
                        "DELETE FROM expense_categories "
                        "WHERE category_key = ? AND parent_key IS NULL "
                        "AND default_bucket IS NULL AND is_hidden = 0",
                        (norm_key,),
                    )
            for item in overrides:
                norm_key = self._norm_category_key(item.expense_type)
                if not norm_key:
                    continue
                clean_label = " ".join(item.expense_type.strip().split())
                clean_parent = " ".join(item.parent_group.strip().split())
                pkey = self._norm_category_key(clean_parent) if clean_parent else ""
                if pkey and clean_parent:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO expense_categories (
                            category_key, name, parent_key, default_bucket, is_hidden, updated_at
                        ) VALUES (?, ?, NULL, NULL, 0, ?)
                        """,
                        (pkey, clean_parent, now),
                    )
                conn.execute(
                    """
                    INSERT INTO expense_categories (
                        category_key, name, parent_key, default_bucket, is_hidden, updated_at
                    ) VALUES (?, ?, ?, NULL, 0, ?)
                    ON CONFLICT(category_key) DO UPDATE SET
                        name = excluded.name,
                        parent_key = excluded.parent_key,
                        is_hidden = 0,
                        updated_at = excluded.updated_at
                    """,
                    (norm_key, clean_label, pkey, now),
                )
                saved += 1
        return saved

    def reset_category_group_overrides(self) -> int:
        """Clear all custom category parent-group overrides so built-in defaults apply."""
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM expense_categories "
                "WHERE parent_key IS NOT NULL AND is_hidden = 0"
            ).fetchone()
            cleared = int(row["cnt"]) if row is not None else 0
            conn.execute(
                "UPDATE expense_categories SET parent_key = NULL, updated_at = ? "
                "WHERE parent_key IS NOT NULL",
                (now,),
            )
            conn.execute(
                "DELETE FROM expense_categories "
                "WHERE parent_key IS NULL AND default_bucket IS NULL AND is_hidden = 0"
            )
            conn.execute("DELETE FROM expense_category_groups")
            return cleared
