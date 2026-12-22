"""SQLite repository mixin for categorization rules CRUD and batch rule application."""

from __future__ import annotations

import sqlite3
from decimal import Decimal
from typing import Any

from centsibility.money import ZERO, quantize_cents
from centsibility.storage.expense_repo import ExpenseRepositoryMixin
from centsibility.storage.models import (
    AccountKind,
    BankTransaction,
    CategorizationRule,
    DepositEligibility,
    EligibilityStatus,
    RuleDirection,
    RuleMatchMode,
)
from centsibility.storage.schema import _utc_now_iso


class RulesRepositoryMixin(ExpenseRepositoryMixin):
    """CRUD, seeding, similarity matching, and batch application of categorization rules."""

    @staticmethod
    def _row_to_categorization_rule(row: sqlite3.Row) -> CategorizationRule:
        cols = set(row.keys())
        return CategorizationRule(
            id=str(row["id"]),
            name=str(row["name"]),
            priority=int(row["priority"]),
            source_bank=str(row["source_bank"]) if row["source_bank"] is not None else None,
            account_kind=(
                AccountKind(str(row["account_kind"]))
                if row["account_kind"] is not None
                else None
            ),
            direction=RuleDirection(str(row["direction"])),
            match_mode=RuleMatchMode(str(row["match_mode"])),
            pattern=str(row["pattern"]),
            match_issuer_category=bool(row["match_issuer_category"]),
            min_amount_usd=(
                Decimal(str(row["min_amount_usd"]))
                if row["min_amount_usd"] is not None and str(row["min_amount_usd"]).strip() != ""
                else None
            ),
            max_amount_usd=(
                Decimal(str(row["max_amount_usd"]))
                if row["max_amount_usd"] is not None and str(row["max_amount_usd"]).strip() != ""
                else None
            ),
            expense_type=str(row["expense_type"]) if row["expense_type"] is not None else None,
            eligible_expense=(
                EligibilityStatus(str(row["eligible_expense"]))
                if row["eligible_expense"] is not None
                else None
            ),
            deposit_type=str(row["deposit_type"]) if row["deposit_type"] is not None else None,
            eligible_deposit=(
                DepositEligibility(str(row["eligible_deposit"]))
                if row["eligible_deposit"] is not None
                else None
            ),
            set_merchant=(
                str(row["set_merchant"])
                if "set_merchant" in cols and row["set_merchant"] is not None
                else None
            ),
            add_tags=str(row["add_tags"] or "") if "add_tags" in cols else "",
            split_spec_json=(
                str(row["split_spec_json"] or "") if "split_spec_json" in cols else ""
            ),
            is_cc_autopay_rule=bool(row["is_cc_autopay_rule"]),
            enabled=bool(row["enabled"]),
        )


    # ------------------------------------------------------------------
    # Categorization Rules & Batch Re-tagging
    # ------------------------------------------------------------------

    def list_categorization_rules(self, *, enabled_only: bool = False) -> list[CategorizationRule]:
        self._ensure_initialized()
        sql = "SELECT * FROM categorization_rules"
        if enabled_only:
            sql += " WHERE enabled = 1"
        sql += " ORDER BY priority ASC, id ASC"
        with self._connect() as conn:
            rows = conn.execute(sql).fetchall()
            return [self._row_to_categorization_rule(r) for r in rows]

    def get_categorization_rule(self, rule_id: str) -> CategorizationRule | None:
        self._ensure_initialized()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM categorization_rules WHERE id = ?", (rule_id,)
            ).fetchone()
            return self._row_to_categorization_rule(row) if row is not None else None

    def upsert_categorization_rule(self, rule: CategorizationRule) -> None:
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO categorization_rules (
                    id, name, priority, source_bank, account_kind, direction,
                    match_mode, pattern, match_issuer_category,
                    min_amount_usd, max_amount_usd,
                    expense_type, eligible_expense, deposit_type, eligible_deposit,
                    set_merchant, add_tags, split_spec_json,
                    is_cc_autopay_rule, enabled, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    priority = excluded.priority,
                    source_bank = excluded.source_bank,
                    account_kind = excluded.account_kind,
                    direction = excluded.direction,
                    match_mode = excluded.match_mode,
                    pattern = excluded.pattern,
                    match_issuer_category = excluded.match_issuer_category,
                    min_amount_usd = excluded.min_amount_usd,
                    max_amount_usd = excluded.max_amount_usd,
                    expense_type = excluded.expense_type,
                    eligible_expense = excluded.eligible_expense,
                    deposit_type = excluded.deposit_type,
                    eligible_deposit = excluded.eligible_deposit,
                    set_merchant = excluded.set_merchant,
                    add_tags = excluded.add_tags,
                    split_spec_json = excluded.split_spec_json,
                    is_cc_autopay_rule = excluded.is_cc_autopay_rule,
                    enabled = excluded.enabled,
                    updated_at = excluded.updated_at
                """,
                (
                    rule.id,
                    rule.name,
                    rule.priority,
                    rule.source_bank,
                    rule.account_kind.value if rule.account_kind is not None else None,
                    rule.direction.value,
                    rule.match_mode.value,
                    rule.pattern,
                    1 if rule.match_issuer_category else 0,
                    str(quantize_cents(rule.min_amount_usd))
                    if rule.min_amount_usd is not None
                    else None,
                    str(quantize_cents(rule.max_amount_usd))
                    if rule.max_amount_usd is not None
                    else None,
                    rule.expense_type,
                    rule.eligible_expense.value if rule.eligible_expense is not None else None,
                    rule.deposit_type,
                    rule.eligible_deposit.value if rule.eligible_deposit is not None else None,
                    rule.set_merchant,
                    rule.add_tags,
                    rule.split_spec_json,
                    1 if rule.is_cc_autopay_rule else 0,
                    1 if rule.enabled else 0,
                    now,
                ),
            )

    def delete_categorization_rule(self, rule_id: str) -> None:
        self._ensure_initialized()
        with self._connect() as conn:
            conn.execute("DELETE FROM categorization_rules WHERE id = ?", (rule_id,))

    def toggle_categorization_rule(self, rule_id: str) -> bool | None:
        """Flip a rule's enabled flag and return the new boolean state (or None if missing)."""
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT enabled FROM categorization_rules WHERE id = ?", (rule_id,)
            ).fetchone()
            if row is None:
                return None
            new_enabled = not bool(row["enabled"])
            conn.execute(
                "UPDATE categorization_rules SET enabled = ?, updated_at = ? WHERE id = ?",
                (1 if new_enabled else 0, now, rule_id),
            )
            return new_enabled

    def seed_starter_categorization_rules(self, rules: list[CategorizationRule]) -> int:
        """Idempotently insert starter rules whose `(pattern, match_mode)` are not yet present."""
        self._ensure_initialized()
        existing = self.list_categorization_rules()
        existing_keys = {(r.pattern.strip().lower(), r.match_mode.value) for r in existing}
        added = 0
        for rule in rules:
            key = (rule.pattern.strip().lower(), rule.match_mode.value)
            if key in existing_keys:
                continue
            self.upsert_categorization_rule(rule)
            existing_keys.add(key)
            added += 1
        return added

    def reapply_rules_to_transactions(
        self,
        *,
        include_all_non_manual: bool = False,
    ) -> int:
        """Re-run active categorization rules on Unreviewed (or all non-manual) transactions."""
        from centsibility.domain.expenses.rules import (
            CompiledRuleSet,
            apply_rules_to_transaction,
        )

        self._ensure_initialized()
        rules = self.list_categorization_rules(enabled_only=True)
        if not rules:
            return 0
        compiled_rules = CompiledRuleSet.from_rules(rules)
        txs = self.list_bank_transactions(include_split_parents=False)
        bucket_overrides = self.get_category_default_buckets()
        updated_count = 0
        now = _utc_now_iso()
        with self._connect() as conn:
            for tx in txs:
                if tx.is_manual_override:
                    continue
                if (
                    not include_all_non_manual
                    and tx.eligible_expense is not EligibilityStatus.UNREVIEWED
                ):
                    continue
                new_tx, matched = apply_rules_to_transaction(
                    tx,
                    compiled_rules,
                    respect_manual_override=True,
                    apply_issuer_fallback=True,
                    bucket_overrides=bucket_overrides,
                )
                if matched is None and new_tx == tx:
                    continue
                if new_tx != tx:
                    conn.execute(
                        """
                        UPDATE bank_transactions
                        SET expense_type = ?, eligible_expense = ?,
                            deposit_type = ?, eligible_deposit = ?,
                            rule_id = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            new_tx.expense_type,
                            new_tx.eligible_expense.value,
                            new_tx.deposit_type,
                            new_tx.eligible_deposit.value,
                            new_tx.rule_id,
                            now,
                            tx.id,
                        ),
                    )
                    updated_count += 1
        return updated_count

    def find_similar_transactions(
        self,
        *,
        pattern: str,
        is_withdrawal: bool,
        exclude_tx_ids: set[str] | list[str] | None = None,
        source_bank: str | None = None,
        account_kind: AccountKind | None = None,
        target_expense_type: str = "",
        target_eligible_expense: EligibilityStatus | None = None,
        target_deposit_type: str = "",
        target_eligible_deposit: DepositEligibility | None = None,
        sample_limit: int = 6,
    ) -> dict[str, Any]:
        """Find other non-split-parent rows matching `pattern` whose tags differ from target.

        When `source_bank` and `account_kind` are `None`, searches across all accounts.
        Also detects if an enabled `CONTAINS` rule already matches `pattern`.
        """
        self._ensure_initialized()
        pat = pattern.strip().lower()
        empty: dict[str, Any] = {
            "total_count": 0,
            "total_usd": ZERO,
            "non_manual_count": 0,
            "non_manual_total_usd": ZERO,
            "manual_count": 0,
            "manual_total_usd": ZERO,
            "samples": [],
            "existing_rule_id": None,
            "existing_rule_name": None,
        }
        if len(pat) < 3:
            return empty

        excluded = set(exclude_tx_ids) if exclude_tx_ids else set()
        txs = self.list_bank_transactions(
            source_bank=source_bank or None,
            account_kind=account_kind,
            include_split_parents=False,
        )

        total_count = 0
        total_usd = ZERO
        non_manual_count = 0
        non_manual_total_usd = ZERO
        manual_count = 0
        manual_total_usd = ZERO
        samples: list[dict[str, Any]] = []

        target_exp_norm = target_expense_type.strip().lower()
        target_dep_norm = target_deposit_type.strip().lower()

        for tx in txs:
            if tx.id in excluded:
                continue
            if pat not in tx.description.lower():
                continue
            if is_withdrawal:
                if tx.withdrawals_usd <= ZERO:
                    continue
                same_type = (not target_exp_norm) or (
                    tx.expense_type.strip().lower() == target_exp_norm
                )
                same_elig = (target_eligible_expense is None) or (
                    tx.eligible_expense is target_eligible_expense
                )
                if same_type and same_elig:
                    continue
                amt = tx.withdrawals_usd
            else:
                if tx.deposits_usd <= ZERO:
                    continue
                same_dep_type = (not target_dep_norm) or (
                    tx.deposit_type.strip().lower() == target_dep_norm
                )
                same_dep_elig = (target_eligible_deposit is None) or (
                    tx.eligible_deposit is target_eligible_deposit
                )
                if same_dep_type and same_dep_elig:
                    continue
                amt = tx.deposits_usd

            total_count += 1
            total_usd = quantize_cents(total_usd + amt)
            if tx.is_manual_override:
                manual_count += 1
                manual_total_usd = quantize_cents(manual_total_usd + amt)
            else:
                non_manual_count += 1
                non_manual_total_usd = quantize_cents(non_manual_total_usd + amt)

            if len(samples) < sample_limit:
                samples.append(
                    {
                        "id": tx.id,
                        "tx_date": tx.tx_date.isoformat(),
                        "account_name": tx.account_name,
                        "source_bank": tx.source_bank,
                        "description": tx.description,
                        "amount_usd": str(amt),
                        "expense_type": tx.expense_type,
                        "eligible_expense": tx.eligible_expense.value,
                        "deposit_type": tx.deposit_type,
                        "eligible_deposit": tx.eligible_deposit.value,
                        "is_manual_override": tx.is_manual_override,
                    }
                )

        existing_rule_id: str | None = None
        existing_rule_name: str | None = None
        target_dir = RuleDirection.WITHDRAWAL if is_withdrawal else RuleDirection.DEPOSIT
        for rule in self.list_categorization_rules(enabled_only=True):
            if rule.match_mode is not RuleMatchMode.CONTAINS:
                continue
            if rule.min_amount_usd is not None or rule.max_amount_usd is not None:
                continue
            if rule.pattern.strip().lower() != pat:
                continue
            if rule.direction not in (RuleDirection.BOTH, target_dir):
                continue
            if source_bank and rule.source_bank and rule.source_bank.lower() != source_bank.lower():
                continue
            if (
                account_kind is not None
                and rule.account_kind is not None
                and rule.account_kind is not account_kind
            ):
                continue
            existing_rule_id = rule.id
            existing_rule_name = rule.name
            break

        return {
            "total_count": total_count,
            "total_usd": total_usd,
            "non_manual_count": non_manual_count,
            "non_manual_total_usd": non_manual_total_usd,
            "manual_count": manual_count,
            "manual_total_usd": manual_total_usd,
            "samples": samples,
            "existing_rule_id": existing_rule_id,
            "existing_rule_name": existing_rule_name,
        }

    def apply_tags_to_similar_transactions(
        self,
        *,
        pattern: str,
        direction: RuleDirection,
        source_bank: str | None = None,
        account_kind: AccountKind | None = None,
        expense_type: str | None = None,
        eligible_expense: EligibilityStatus | None = None,
        deposit_type: str | None = None,
        eligible_deposit: DepositEligibility | None = None,
        include_manual: bool = False,
        exclude_tx_ids: set[str] | None = None,
        auto_fill_unreviewed_bucket: bool = True,
    ) -> list[BankTransaction]:
        """Batch-update transactions matching `pattern` WITHOUT creating a categorization rule."""
        from centsibility.domain.expenses.taxonomy import default_bucket_for_category

        self._ensure_initialized()
        pat = pattern.strip().lower()
        if len(pat) < 3:
            return []

        excluded = exclude_tx_ids or set()
        bucket_overrides = self.get_category_default_buckets()
        txs = self.list_bank_transactions(
            source_bank=source_bank or None,
            account_kind=account_kind,
            include_split_parents=False,
        )
        updated_rows: list[BankTransaction] = []
        now = _utc_now_iso()
        with self._connect() as conn:
            for tx in txs:
                if tx.id in excluded:
                    continue
                if tx.is_manual_override and not include_manual:
                    continue
                if pat not in tx.description.lower():
                    continue
                if direction is RuleDirection.WITHDRAWAL and tx.withdrawals_usd <= ZERO:
                    continue
                if direction is RuleDirection.DEPOSIT and tx.deposits_usd <= ZERO:
                    continue

                new_exp_type = tx.expense_type
                new_elig_exp = tx.eligible_expense
                new_dep_type = tx.deposit_type
                new_elig_dep = tx.eligible_deposit

                if tx.withdrawals_usd > ZERO and direction in (
                    RuleDirection.WITHDRAWAL,
                    RuleDirection.BOTH,
                ):
                    if expense_type is not None and expense_type.strip():
                        new_exp_type = expense_type.strip()[:120]
                    if eligible_expense is not None:
                        new_elig_exp = eligible_expense
                    elif (
                        auto_fill_unreviewed_bucket
                        and expense_type is not None
                        and expense_type.strip()
                        and tx.eligible_expense is EligibilityStatus.UNREVIEWED
                    ):
                        default_elig = default_bucket_for_category(
                            expense_type, bucket_overrides=bucket_overrides
                        )
                        if default_elig is not EligibilityStatus.UNREVIEWED:
                            new_elig_exp = default_elig

                if tx.deposits_usd > ZERO and direction in (
                    RuleDirection.DEPOSIT,
                    RuleDirection.BOTH,
                ):
                    if deposit_type is not None and deposit_type.strip():
                        new_dep_type = deposit_type.strip()[:120]
                    if eligible_deposit is not None:
                        new_elig_dep = eligible_deposit

                if (
                    new_exp_type == tx.expense_type
                    and new_elig_exp is tx.eligible_expense
                    and new_dep_type == tx.deposit_type
                    and new_elig_dep is tx.eligible_deposit
                ):
                    continue

                conn.execute(
                    """
                    UPDATE bank_transactions
                    SET expense_type = ?, eligible_expense = ?,
                        deposit_type = ?, eligible_deposit = ?,
                        is_manual_override = 1, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_exp_type,
                        new_elig_exp.value,
                        new_dep_type,
                        new_elig_dep.value,
                        now,
                        tx.id,
                    ),
                )
                updated_rows.append(
                    tx.model_copy(
                        update={
                            "expense_type": new_exp_type,
                            "eligible_expense": new_elig_exp,
                            "deposit_type": new_dep_type,
                            "eligible_deposit": new_elig_dep,
                            "is_manual_override": True,
                        }
                    )
                )
        return updated_rows

    def apply_single_rule_to_transactions_detailed(
        self,
        rule: CategorizationRule,
        *,
        include_manual: bool = False,
    ) -> list[BankTransaction]:
        """Apply one specific rule directly to all matching transactions and return updated rows."""
        from centsibility.domain.expenses.rules import rule_matches_transaction
        from centsibility.domain.expenses.taxonomy import default_bucket_for_category

        self._ensure_initialized()
        txs = self.list_bank_transactions(include_split_parents=False)
        bucket_overrides = self.get_category_default_buckets()
        updated_rows: list[BankTransaction] = []
        now = _utc_now_iso()
        with self._connect() as conn:
            for tx in txs:
                if tx.is_manual_override and not include_manual:
                    continue
                if not rule_matches_transaction(rule, tx):
                    continue
                new_exp_type = tx.expense_type
                new_elig_exp = tx.eligible_expense
                new_dep_type = tx.deposit_type
                new_elig_dep = tx.eligible_deposit
                if tx.withdrawals_usd > ZERO:
                    if rule.expense_type is not None:
                        new_exp_type = rule.expense_type
                    if rule.eligible_expense is not None:
                        new_elig_exp = rule.eligible_expense
                    elif rule.expense_type is not None:
                        new_elig_exp = default_bucket_for_category(
                            rule.expense_type, bucket_overrides=bucket_overrides
                        )
                if tx.deposits_usd > ZERO:
                    if rule.deposit_type is not None:
                        new_dep_type = rule.deposit_type
                    if rule.eligible_deposit is not None:
                        new_elig_dep = rule.eligible_deposit
                if (
                    new_exp_type == tx.expense_type
                    and new_elig_exp is tx.eligible_expense
                    and new_dep_type == tx.deposit_type
                    and new_elig_dep is tx.eligible_deposit
                    and tx.rule_id == rule.id
                ):
                    continue
                conn.execute(
                    """
                    UPDATE bank_transactions
                    SET expense_type = ?, eligible_expense = ?,
                        deposit_type = ?, eligible_deposit = ?,
                        rule_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        new_exp_type,
                        new_elig_exp.value,
                        new_dep_type,
                        new_elig_dep.value,
                        rule.id,
                        now,
                        tx.id,
                    ),
                )
                updated_rows.append(
                    tx.model_copy(
                        update={
                            "expense_type": new_exp_type,
                            "eligible_expense": new_elig_exp,
                            "deposit_type": new_dep_type,
                            "eligible_deposit": new_elig_dep,
                            "rule_id": rule.id,
                        }
                    )
                )
        return updated_rows

    def apply_single_rule_to_transactions(
        self,
        rule: CategorizationRule,
        *,
        include_manual: bool = False,
    ) -> int:
        """Apply one specific newly-created rule directly to all matching transactions."""
        return len(
            self.apply_single_rule_to_transactions_detailed(
                rule,
                include_manual=include_manual,
            )
        )

