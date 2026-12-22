"""SQLite repository mixin for double-count detection & checking CC autopay matching."""

from __future__ import annotations

from typing import Any

from centsibility.money import ZERO
from centsibility.storage.models import AccountKind, EligibilityStatus
from centsibility.storage.rules_repo import RulesRepositoryMixin
from centsibility.storage.schema import _utc_now_iso


class CcReconcileRepositoryMixin(RulesRepositoryMixin):
    """Double-count summaries and checking credit-card autopay reconciliation decisions."""

    # ------------------------------------------------------------------
    # Double-Count Guard & Credit-Card Payment Matching
    # ------------------------------------------------------------------

    def get_double_count_summaries(self) -> dict[int, Any]:
        """Return `{tax_year: DoubleCountSummary}` for overlapping card CSVs + checking autopays."""
        from centsibility.domain.expenses.cc_matching import find_double_count_candidates

        self._ensure_initialized()
        rules = self.list_categorization_rules()
        cc_rule_ids = {r.id for r in rules if r.is_cc_autopay_rule}
        txs = self.list_bank_transactions(include_split_parents=False)
        return find_double_count_candidates(txs, cc_autopay_rule_ids=cc_rule_ids)

    def exclude_double_count_cc_autopays(self, tax_year: int) -> int:
        """Atomically exclude all flagged checking CC autopays in `tax_year`."""
        summaries = self.get_double_count_summaries()
        summary = summaries.get(tax_year)
        if summary is None or not summary.flagged_tx_ids:
            return 0
        return self.bulk_update_bank_transactions(
            list(summary.flagged_tx_ids),
            expense_type="CC Payment",
            eligible_expense=EligibilityStatus.EXCLUDED,
            double_count_status="excluded_cc_autopay",
        )

    def auto_match_cc_payments(self) -> tuple[int, int]:
        """Auto-mark exact-matched checking CC payments as `CC Payment / Excluded`.

        Only exact cent-amount matches (±10 days, same issuer) are auto-excluded so a second
        non-imported card from the same issuer is never silently dropped.
        Returns `(exact_matched_count, same_issuer_flagged_count)`.
        """
        from centsibility.domain.expenses.cc_matching import match_checking_cc_payments_to_cards

        self._ensure_initialized()
        rules = self.list_categorization_rules()
        cc_rule_ids = {r.id for r in rules if r.is_cc_autopay_rule}
        txs = self.list_bank_transactions(include_split_parents=False)
        res = match_checking_cc_payments_to_cards(txs, cc_autopay_rule_ids=cc_rule_ids)

        exact_cnt = 0
        now = _utc_now_iso()
        with self._connect() as conn:
            for tx_id in res.exact_matched_tx_ids:
                cur = conn.execute(
                    """
                    UPDATE bank_transactions
                    SET expense_type = 'CC Payment',
                        eligible_expense = 'Excluded',
                        double_count_status = 'matched_cc_payment',
                        updated_at = ?
                    WHERE id = ? AND double_count_status != 'dismissed'
                    """,
                    (now, tx_id),
                )
                exact_cnt += int(cur.rowcount)
        return (exact_cnt, len(res.issuer_matched_tx_ids))

    def list_imported_credit_card_issuers(self, *, tax_year: int | None = None) -> set[str]:
        """Return distinct credit-card `source_bank` slugs imported (optionally for `tax_year`)."""
        self._ensure_initialized()
        with self._connect() as conn:
            if tax_year is not None:
                rows = conn.execute(
                    "SELECT DISTINCT LOWER(source_bank) AS sb FROM bank_transactions "
                    "WHERE account_kind = 'credit_card' AND is_split_parent = 0 AND tax_year = ?",
                    (tax_year,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT DISTINCT LOWER(source_bank) AS sb FROM bank_transactions "
                    "WHERE account_kind = 'credit_card' AND is_split_parent = 0"
                ).fetchall()
            return {str(r["sb"]) for r in rows}

    def track_cc_issuer_via_checking(
        self,
        issuer_key: str,
        *,
        spend_bucket: EligibilityStatus,
        tax_year: int | None = None,
    ) -> tuple[int, int]:
        """Track a non-imported credit card directly via its checking autopays.

        Tags matching Unreviewed checking `Credit Card` rows as `Credit Card (<Issuer>)` /
        `spend_bucket` and updates matching starter CC autopay rules for future imports.
        Returns `(updated_tx_count, updated_rule_count)`.
        """
        from centsibility.domain.expenses.cc_matching import (
            infer_cc_issuer,
            infer_cc_issuer_from_description,
            issuer_display_label,
        )

        self._ensure_initialized()
        norm_key = issuer_key.strip().lower()
        label = issuer_display_label(None if norm_key == "other" else norm_key)
        cat_name = f"Credit Card ({label})" if norm_key != "other" else "Credit Card"

        txs = self.list_bank_transactions(
            tax_year=tax_year,
            account_kind=AccountKind.BANK,
            eligible_expense=EligibilityStatus.UNREVIEWED,
            include_split_parents=False,
        )
        matching_tx_ids = [
            tx.id
            for tx in txs
            if tx.withdrawals_usd > ZERO
            and tx.expense_type.strip().lower() == "credit card"
            and (infer_cc_issuer(tx) or "other") == norm_key
        ]

        all_rules = self.list_categorization_rules() if norm_key != "other" else []

        now = _utc_now_iso()
        updated_tx = 0
        updated_rules = 0
        with self._connect() as conn:
            for tx_id in matching_tx_ids:
                cur = conn.execute(
                    """
                    UPDATE bank_transactions
                    SET expense_type = ?, eligible_expense = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (cat_name, spend_bucket.value, now, tx_id),
                )
                updated_tx += int(cur.rowcount)

            for rule in all_rules:
                if not rule.is_cc_autopay_rule:
                    continue
                if infer_cc_issuer_from_description(rule.pattern) == norm_key:
                    cur = conn.execute(
                        """
                        UPDATE categorization_rules
                        SET expense_type = ?, eligible_expense = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (cat_name, spend_bucket.value, now, rule.id),
                    )
                    updated_rules += int(cur.rowcount)
        return (updated_tx, updated_rules)

    def exclude_cc_issuer_checking_payments(
        self,
        issuer_key: str,
        *,
        tax_year: int | None = None,
    ) -> int:
        """Exclude all non-excluded checking CC autopays for a single issuer as transfers.

        Explicitly honors user intent even if a row previously had `double_count_status`
        set (e.g. `dismissed`), ensuring every row shown in the per-issuer CC panel is excluded.
        """
        from centsibility.domain.expenses.cc_matching import infer_cc_issuer

        self._ensure_initialized()
        norm_key = issuer_key.strip().lower()
        cc_rule_ids = {r.id for r in self.list_categorization_rules() if r.is_cc_autopay_rule}
        txs = self.list_bank_transactions(
            tax_year=tax_year,
            account_kind=AccountKind.BANK,
            include_split_parents=False,
        )
        target_ids: list[str] = []
        for tx in txs:
            if tx.withdrawals_usd <= ZERO or tx.eligible_expense is EligibilityStatus.EXCLUDED:
                continue
            exp_l = tx.expense_type.strip().lower()
            is_cc = (
                exp_l == "credit card"
                or exp_l.startswith("credit card (")
                or (tx.rule_id is not None and tx.rule_id in cc_rule_ids)
            )
            if is_cc and (infer_cc_issuer(tx) or "other") == norm_key:
                target_ids.append(tx.id)
        if not target_ids:
            return 0
        return self.bulk_update_bank_transactions(
            target_ids,
            expense_type="CC Payment",
            eligible_expense=EligibilityStatus.EXCLUDED,
            double_count_status="excluded_cc_autopay",
        )

    def apply_cc_payment_decisions(
        self,
        decisions: list[tuple[str, str, str]],
    ) -> tuple[int, int]:
        """Apply row-level checking CC payment decisions in one atomic transaction.

        Each decision is `(tx_id, action, card_label)` where `action` is one of:
        `exclude`, `count_fixed`, `count_discretionary`, `count_maybe`.
        Returns `(excluded_count, counted_count)`.
        """
        action_buckets = {
            "count_fixed": EligibilityStatus.FIXED,
            "count_discretionary": EligibilityStatus.DISCRETIONARY,
            "count_maybe": EligibilityStatus.MAYBE,
        }
        self._ensure_initialized()
        if not decisions:
            return (0, 0)
        now = _utc_now_iso()
        excluded_count = 0
        counted_count = 0
        with self._connect() as conn:
            for tx_id, action, card_label in decisions:
                clean_id = tx_id.strip()
                clean_action = action.strip().lower()
                if not clean_id:
                    continue
                if clean_action == "exclude":
                    cur = conn.execute(
                        """
                        UPDATE bank_transactions
                        SET expense_type = 'CC Payment',
                            eligible_expense = ?,
                            double_count_status = 'excluded_cc_autopay',
                            is_manual_override = 1,
                            updated_at = ?
                        WHERE id = ? AND account_kind = ? AND is_split_parent = 0
                        """,
                        (
                            EligibilityStatus.EXCLUDED.value,
                            now,
                            clean_id,
                            AccountKind.BANK.value,
                        ),
                    )
                    excluded_count += int(cur.rowcount)
                elif clean_action in action_buckets:
                    bucket = action_buckets[clean_action]
                    label = card_label.strip()[:80] or "Credit Card"
                    cur = conn.execute(
                        """
                        UPDATE bank_transactions
                        SET expense_type = ?,
                            eligible_expense = ?,
                            double_count_status = 'dismissed',
                            is_manual_override = 1,
                            updated_at = ?
                        WHERE id = ? AND account_kind = ? AND is_split_parent = 0
                        """,
                        (
                            label,
                            bucket.value,
                            now,
                            clean_id,
                            AccountKind.BANK.value,
                        ),
                    )
                    counted_count += int(cur.rowcount)
        return (excluded_count, counted_count)

    def dismiss_double_count_warning(self, tx_id: str) -> bool:
        """Mark a single checking transaction as intentionally kept (dismiss double-count flag)."""
        self._ensure_initialized()
        now = _utc_now_iso()
        with self._connect() as conn:
            cur = conn.execute(
                "UPDATE bank_transactions SET double_count_status = 'dismissed', updated_at = ? "
                "WHERE id = ?",
                (now, tx_id),
            )
            return cur.rowcount == 1

