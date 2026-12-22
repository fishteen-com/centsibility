"""Spending Analyzer routes: Bank/Card CSV Import, Generic Mapper, and Categorization Rules."""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from centsibility.domain.expenses.rules import (
    ImportPreviewSummary,
    RerunDiffPreview,
    RuleImpactPreview,
    build_import_preview,
    build_starter_rules,
    deserialize_transactions_payload,
    preview_rerun_rules_diff,
    preview_rule_impact,
)
from centsibility.domain.expenses.taxonomy import STARTER_DEPOSIT_TYPES
from centsibility.ingestion.bank_csv import (
    BankCsvFormat,
    BankCsvParseError,
    GenericColumnMapping,
    decode_csv_bytes,
    detect_csv_headers,
    parse_bank_csv,
)
from centsibility.ingestion.bank_registry import (
    list_bank_yaml_formats,
    load_bank_yaml_registry,
)
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import (
    AccountKind,
    CategorizationRule,
    DepositEligibility,
    EligibilityStatus,
    RuleDirection,
    RuleMatchMode,
)
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.expenses._common import (
    category_default_buckets_map,
    expense_type_options_from_tree,
    load_category_tree,
    parse_optional_amount_bound,
    resolve_custom_category,
)
from centsibility.web.forms import (
    fbool,
    format_validation_error,
    fstr,
    parse_int,
    read_bounded_upload,
    set_flash,
)
from centsibility.web.templating import templates

router = APIRouter()

def _format_choices() -> tuple[tuple[str, str], ...]:
    yaml_choices = tuple((spec.id, spec.label) for spec in list_bank_yaml_formats())
    return (
        (
            BankCsvFormat.AUTO.value,
            "Auto-Detect (Chase / Capital One / Discover / Citi / Amex / BofA / YAML Formats)",
        ),
        (BankCsvFormat.SFCU.value, "SFCU Checking / Savings"),
        (BankCsvFormat.CHASE_BANK.value, "Chase Checking / Savings"),
        (BankCsvFormat.CHASE_CARD.value, "Chase Credit Card"),
        (BankCsvFormat.CAPITAL_ONE.value, "Capital One Credit Card"),
        (BankCsvFormat.DISCOVER.value, "Discover Credit Card"),
        (BankCsvFormat.CITI.value, "Citi Credit Card"),
        (BankCsvFormat.AMEX.value, "American Express Credit Card"),
        (BankCsvFormat.BOFA.value, "Bank of America"),
        (BankCsvFormat.APPLE_CARD.value, "Apple Card"),
        *yaml_choices,
        (BankCsvFormat.CUSTOM.value, "Generic CSV Column Mapper"),
    )


def _render_import_page(
    request: Request,
    store: CentsibilityStore,
    *,
    import_preview: ImportPreviewSummary | None = None,
    rerun_preview: RerunDiffPreview | None = None,
    custom_mapper_csv: str | None = None,
    custom_mapper_headers: list[str] | None = None,
    editing_rule_id: str | None = None,
    flash_ok: str | None = None,
    flash_err: str | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    rules = store.list_categorization_rules()
    stats = store.get_bank_transaction_stats()
    _, flat_nodes, _, _ = load_category_tree(store)
    expense_type_options = expense_type_options_from_tree(flat_nodes)
    editing_rule = store.get_categorization_rule(editing_rule_id) if editing_rule_id else None
    editing_rule_impact: RuleImpactPreview | None = None
    if editing_rule is not None:
        all_txs = store.list_bank_transactions(include_split_parents=False)
        editing_rule_impact = preview_rule_impact(
            editing_rule,
            all_txs,
            rules,
            bucket_overrides=store.get_category_default_buckets(),
            sample_limit=50,
        )
    recent_backups = store.list_online_backups(limit=8)

    # Build Jan–Dec statement coverage matrix for the latest imported year
    coverage_year: int | None = None
    coverage_rows: list[dict[str, object]] = []
    years = store.list_bank_transaction_years()
    if years:
        coverage_year = years[0]
        yr_txs = store.list_bank_transactions(tax_year=coverage_year, include_split_parents=False)
        acct_months: dict[tuple[str, str], set[int]] = {}
        for tx in yr_txs:
            key = (tx.account_name, tx.source_bank)
            acct_months.setdefault(key, set()).add(tx.tx_date.month)
        for (aname, sbank), months_set in sorted(acct_months.items()):
            coverage_rows.append(
                {
                    "account_name": aname,
                    "source_bank": sbank,
                    "months": [m in months_set for m in range(1, 13)],
                    "count": len(months_set),
                }
            )

    reconciliations = (
        store.list_statement_reconciliations(tax_year=coverage_year) if coverage_year else []
    )
    return templates.TemplateResponse(
        request,
        "expenses_import.html",
        {
            "flash_ok": flash_ok,
            "flash_err": flash_err,
            "format_choices": _format_choices(),
            "rules": rules,
            "editing_rule": editing_rule,
            "editing_rule_impact": editing_rule_impact,
            "rerun_preview": rerun_preview,
            "recent_backups": recent_backups,
            "stats": stats,
            "coverage_year": coverage_year,
            "coverage_rows": coverage_rows,
            "reconciliations": reconciliations,
            "import_preview": import_preview,
            "custom_mapper_csv": custom_mapper_csv,
            "custom_mapper_headers": custom_mapper_headers or [],
            "expense_type_options": expense_type_options,
            "category_default_buckets": category_default_buckets_map(store),
            "deposit_type_options": STARTER_DEPOSIT_TYPES,
            "account_kinds": list(AccountKind),
            "rule_directions": list(RuleDirection),
            "rule_match_modes": list(RuleMatchMode),
            "eligibility_options": [
                EligibilityStatus.FIXED,
                EligibilityStatus.DISCRETIONARY,
                EligibilityStatus.MAYBE,
                EligibilityStatus.EXCLUDED,
            ],
            "deposit_eligibility_options": [
                DepositEligibility.YES,
                DepositEligibility.MAYBE,
                DepositEligibility.NO,
            ],
        },
        status_code=status_code,
    )


@router.get("/import", response_class=HTMLResponse)
def expenses_import_view(
    request: Request, store: StoreDep, edit_rule: str | None = None
) -> Response:
    return _render_import_page(request, store, editing_rule_id=edit_rule)


@router.post("/import/preview", response_class=HTMLResponse)
async def expenses_import_preview(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    fmt_raw = fstr(form, "csv_format", BankCsvFormat.AUTO.value)
    account_name_override = fstr(form, "account_name_override") or None
    raw_csv_text = fstr(form, "raw_csv_text")

    fmt: BankCsvFormat | str
    try:
        fmt = BankCsvFormat(fmt_raw)
    except ValueError:
        if fmt_raw.strip().lower() in load_bank_yaml_registry():
            fmt = fmt_raw.strip().lower()
        else:
            return _render_import_page(
                request,
                store,
                flash_err=f"Unsupported CSV format: {fmt_raw!r}",
                status_code=400,
            )

    csv_text = raw_csv_text
    upload_filename = ""
    if not csv_text:
        upload = form.get("csv_file")
        if not isinstance(upload, UploadFile):
            return _render_import_page(
                request,
                store,
                flash_err="Please choose a CSV, OFX, or QFX file to upload.",
                status_code=400,
            )
        upload_filename = upload.filename or ""
        try:
            raw_bytes = await read_bounded_upload(upload, label="Bank/Card Statement")
            csv_text = decode_csv_bytes(raw_bytes)
        except (ValueError, BankCsvParseError) as exc:
            return _render_import_page(request, store, flash_err=str(exc), status_code=400)

    if not csv_text.strip():
        return _render_import_page(
            request, store, flash_err="Uploaded statement file is empty.", status_code=400
        )

    from centsibility.ingestion.bank_csv import is_ofx_payload, parse_ofx_statement_text

    if is_ofx_payload(csv_text, upload_filename):
        try:
            parsed = parse_ofx_statement_text(
                csv_text, account_name_override=account_name_override
            )
        except BankCsvParseError as exc:
            return _render_import_page(request, store, flash_err=str(exc), status_code=400)
    else:
        # Generic CSV Mapper step 1: inspect headers if column mapping not yet submitted
        if fmt is BankCsvFormat.CUSTOM and not fstr(form, "map_date_col"):
            headers = detect_csv_headers(csv_text)
            if not headers:
                return _render_import_page(
                    request,
                    store,
                    flash_err="Could not detect any header columns in the uploaded CSV.",
                    status_code=400,
                )
            return _render_import_page(
                request,
                store,
                custom_mapper_csv=csv_text,
                custom_mapper_headers=headers,
                flash_ok=(
                    f"Detected {len(headers)} columns. "
                    "Map the fields below to preview your import."
                ),
            )

        custom_mapping: GenericColumnMapping | None = None
        if fmt is BankCsvFormat.CUSTOM:
            try:
                acct_kind = AccountKind(fstr(form, "map_account_kind", AccountKind.BANK.value))
            except ValueError:
                acct_kind = AccountKind.BANK
            custom_mapping = GenericColumnMapping(
                date_col=fstr(form, "map_date_col"),
                description_col=fstr(form, "map_description_col"),
                amount_col=fstr(form, "map_amount_col") or None,
                debit_col=fstr(form, "map_debit_col") or None,
                credit_col=fstr(form, "map_credit_col") or None,
                account_col=fstr(form, "map_account_col") or None,
                category_col=fstr(form, "map_category_col") or None,
                positive_is_spend=fstr(form, "map_sign_mode") == "positive_is_spend",
                source_bank=fstr(form, "map_source_bank", "custom") or "custom",
                account_name=fstr(form, "map_account_name", "Account") or "Account",
                account_kind=acct_kind,
            )

        try:
            parsed = parse_bank_csv(
                csv_text,
                fmt=fmt,
                account_name_override=account_name_override,
                custom_mapping=custom_mapping,
            )
        except BankCsvParseError as exc:
            # If auto-detect failed, gracefully offer the Generic CSV column mapper
            if fmt is BankCsvFormat.AUTO:
                headers = detect_csv_headers(csv_text)
                if headers:
                    return _render_import_page(
                        request,
                        store,
                        custom_mapper_csv=csv_text,
                        custom_mapper_headers=headers,
                        flash_err=(
                            f"{exc} Map your columns below to import with the Generic CSV Mapper."
                        ),
                        status_code=400,
                    )
            return _render_import_page(request, store, flash_err=str(exc), status_code=400)

    existing_fps = store.existing_import_fingerprints()
    rules = store.list_categorization_rules(enabled_only=True)
    cc_years, bank_cc_years = store.existing_credit_card_and_bank_cc_years()

    preview = build_import_preview(
        detected_format=parsed.detected_format.value,
        parsed_transactions=parsed.transactions,
        existing_fingerprints=existing_fps,
        rules=rules,
        existing_credit_card_years=cc_years,
        existing_bank_cc_autopay_years=bank_cc_years,
        skipped_pending_count=parsed.skipped_pending_count,
        parser_warnings=parsed.warnings,
        bucket_overrides=store.get_category_default_buckets(),
    )
    return _render_import_page(request, store, import_preview=preview)


@router.post("/import/commit")
async def expenses_import_commit(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    payload_json = fstr(form, "payload_json")
    if not payload_json:
        set_flash(request, err="Missing import preview payload.")
        return RedirectResponse("/expenses/import", status_code=303)

    try:
        txs = deserialize_transactions_payload(payload_json)
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Invalid import payload: {exc}")
        return RedirectResponse("/expenses/import", status_code=303)

    inserted, skipped = store.insert_bank_transactions(txs)
    exact_cc, _flagged_cc = store.auto_match_cc_payments()
    msg = f"Imported {inserted} new transaction(s)."
    if skipped > 0:
        msg += f" Skipped {skipped} duplicate(s)."
    if exact_cc > 0:
        msg += (
            f" Auto-matched {exact_cc} checking CC payment(s) to imported card CSVs "
            "(marked CC Payment / Excluded)."
        )
    set_flash(request, ok=msg)
    return RedirectResponse("/expenses/import", status_code=303)


def _build_rule_from_form(
    form: CsrfFormDep, *, allow_blank_name: bool = False
) -> CategorizationRule:
    rule_id = fstr(form, "rule_id") or uuid.uuid4().hex
    priority = parse_int(fstr(form, "priority", "100"), "Priority", default=100)
    source_bank_raw = fstr(form, "source_bank")
    acct_kind_raw = fstr(form, "account_kind")
    elig_exp_raw = fstr(form, "eligible_expense")
    elig_dep_raw = fstr(form, "eligible_deposit")
    min_amt = parse_optional_amount_bound(fstr(form, "min_amount_usd"), "Min Amount (USD)")
    max_amt = parse_optional_amount_bound(fstr(form, "max_amount_usd"), "Max Amount (USD)")
    raw_name = fstr(form, "name")
    if allow_blank_name and not raw_name:
        raw_name = "Draft Rule"

    return CategorizationRule(
        id=rule_id,
        name=raw_name,
        priority=priority,
        source_bank=source_bank_raw or None,
        account_kind=AccountKind(acct_kind_raw) if acct_kind_raw else None,
        direction=RuleDirection(fstr(form, "direction", RuleDirection.BOTH.value)),
        match_mode=RuleMatchMode(fstr(form, "match_mode", RuleMatchMode.CONTAINS.value)),
        pattern=fstr(form, "pattern"),
        match_issuer_category=fbool(form, "match_issuer_category"),
        min_amount_usd=min_amt,
        max_amount_usd=max_amt,
        expense_type=resolve_custom_category(form, "expense_type", "expense_type_custom") or None,
        eligible_expense=EligibilityStatus(elig_exp_raw) if elig_exp_raw else None,
        deposit_type=fstr(form, "deposit_type") or None,
        eligible_deposit=DepositEligibility(elig_dep_raw) if elig_dep_raw else None,
        set_merchant=fstr(form, "set_merchant") or None,
        add_tags=fstr(form, "add_tags"),
        split_spec_json=fstr(form, "split_spec_json"),
        is_cc_autopay_rule=fbool(form, "is_cc_autopay_rule"),
        enabled=fbool(form, "enabled") if "enabled" in form else True,
    )


@router.post("/rules/preview-impact")
async def expenses_rule_preview_impact(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> JSONResponse:
    _ = request
    pattern = fstr(form, "pattern")
    if not pattern:
        return JSONResponse(
            {
                "ok": True,
                "empty_pattern": True,
                "matched_count": 0,
                "matched_total_usd": "0.00",
                "would_change_count": 0,
                "would_change_total_usd": "0.00",
                "unchanged_count": 0,
                "manual_protected_count": 0,
                "shadowed_count": 0,
                "truncated": False,
                "rows": [],
            }
        )
    try:
        candidate = _build_rule_from_form(form, allow_blank_name=True)
    except ValidationError as exc:
        return JSONResponse(
            {"ok": False, "error": f"Rule validation error: {format_validation_error(exc)}"},
            status_code=400,
        )
    except ValueError as exc:
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    all_txs = store.list_bank_transactions(include_split_parents=False)
    existing_rules = store.list_categorization_rules()
    impact = preview_rule_impact(
        candidate,
        all_txs,
        existing_rules,
        bucket_overrides=store.get_category_default_buckets(),
        sample_limit=50,
    )
    return JSONResponse(
        {
            "ok": True,
            "empty_pattern": False,
            "matched_count": impact.matched_count,
            "matched_total_usd": str(impact.matched_total_usd),
            "would_change_count": impact.would_change_count,
            "would_change_total_usd": str(impact.would_change_total_usd),
            "unchanged_count": impact.unchanged_count,
            "manual_protected_count": impact.manual_protected_count,
            "shadowed_count": impact.shadowed_count,
            "truncated": impact.truncated,
            "rows": [
                {
                    "tx_id": r.tx_id,
                    "tx_date": r.tx_date,
                    "account_name": r.account_name,
                    "source_bank": r.source_bank,
                    "description": r.description,
                    "amount_usd": str(r.amount_usd),
                    "is_deposit": r.is_deposit,
                    "before_expense_type": r.before_expense_type,
                    "before_eligible_expense": r.before_eligible_expense,
                    "before_deposit_type": r.before_deposit_type,
                    "before_eligible_deposit": r.before_eligible_deposit,
                    "after_expense_type": r.after_expense_type,
                    "after_eligible_expense": r.after_eligible_expense,
                    "after_deposit_type": r.after_deposit_type,
                    "after_eligible_deposit": r.after_eligible_deposit,
                    "status": r.status,
                    "shadowed_by_rule_name": r.shadowed_by_rule_name,
                }
                for r in impact.rows
            ],
        }
    )


@router.post("/rules/save")
async def expenses_rule_save(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    try:
        rule = _build_rule_from_form(form)
        store.upsert_categorization_rule(rule)
        set_flash(request, ok=f"Saved categorization rule '{rule.name}'.")
    except ValidationError as exc:
        set_flash(request, err=f"Rule validation error: {format_validation_error(exc)}")
    except ValueError as exc:
        set_flash(request, err=f"Rule error: {exc}")
    return RedirectResponse("/expenses/import", status_code=303)


@router.post("/rules/{rule_id}/toggle")
async def expenses_rule_toggle(
    request: Request, rule_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    new_state = store.toggle_categorization_rule(rule_id)
    if new_state is None:
        set_flash(request, err="Categorization rule not found.")
    else:
        set_flash(request, ok=f"Rule {'enabled' if new_state else 'paused'}.")
    return RedirectResponse("/expenses/import", status_code=303)


@router.post("/rules/{rule_id}/delete")
async def expenses_rule_delete(
    request: Request, rule_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    store.delete_categorization_rule(rule_id)
    set_flash(request, ok="Deleted categorization rule.")
    return RedirectResponse("/expenses/import", status_code=303)


@router.post("/reconciliations/save")
async def expenses_reconciliation_save(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    from centsibility.money import parse_number, quantize_cents
    from centsibility.storage.models import StatementReconciliation

    try:
        tax_year = parse_int(fstr(form, "tax_year"), "Year")
        month = parse_int(fstr(form, "month"), "Month")
        acct_key = fstr(form, "account_key")
        if "|" in acct_key:
            sbank, aname = acct_key.split("|", 1)
        else:
            sbank, aname = fstr(form, "source_bank", "custom"), fstr(form, "account_name")
        bal = quantize_cents(parse_number(fstr(form, "statement_ending_balance_usd")))
        rec = StatementReconciliation(
            id=uuid.uuid4().hex,
            tax_year=tax_year,
            month=month,
            source_bank=sbank.strip() or "custom",
            account_name=aname.strip() or "Account",
            statement_ending_balance_usd=bal,
            notes=fstr(form, "notes"),
        )
        store.upsert_statement_reconciliation(rec)
        set_flash(
            request,
            ok=(
                f"Recorded statement balance for {rec.account_name} "
                f"({rec.tax_year}-{rec.month:02d}): ${bal:,.2f}."
            ),
        )
    except ValueError as exc:
        set_flash(request, err=str(exc))
    return RedirectResponse("/expenses/import#coverage-matrix", status_code=303)


@router.post("/reconciliations/{rec_id}/delete")
async def expenses_reconciliation_delete(
    request: Request, rec_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    store.delete_statement_reconciliation(rec_id)
    set_flash(request, ok="Removed statement reconciliation entry.")
    return RedirectResponse("/expenses/import#coverage-matrix", status_code=303)


@router.post("/rules/seed-starter")
async def expenses_rules_seed_starter(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    added = store.seed_starter_categorization_rules(build_starter_rules())
    if added > 0:
        set_flash(request, ok=f"Added {added} recommended starter rule(s).")
    else:
        set_flash(request, ok="All recommended starter rules are already loaded.")
    return RedirectResponse("/expenses/import", status_code=303)


@router.post("/rules/rerun/preview", response_class=HTMLResponse)
async def expenses_rules_rerun_preview(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    include_all = fbool(form, "include_all_non_manual")
    rules = store.list_categorization_rules(enabled_only=True)
    all_txs = store.list_bank_transactions(include_split_parents=False)
    diff = preview_rerun_rules_diff(
        all_txs,
        rules,
        include_all_non_manual=include_all,
        bucket_overrides=store.get_category_default_buckets(),
        sample_limit=100,
    )
    return _render_import_page(request, store, rerun_preview=diff)


@router.post("/rules/rerun")
async def expenses_rules_rerun(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    include_all = fbool(form, "include_all_non_manual")
    label = "pre-rerun-all" if include_all else "pre-rerun-unreviewed"
    backup_path = store.create_online_backup(label=label)
    updated = store.reapply_rules_to_transactions(include_all_non_manual=include_all)
    exact_cc, _flagged_cc = store.auto_match_cc_payments()
    scope = "all non-manual" if include_all else "unreviewed"
    msg = (
        f"Backup saved ({backup_path.name}). "
        f"Re-ran active rules across {scope} rows: updated {updated} transaction(s)."
    )
    if exact_cc > 0:
        msg += f" Auto-matched {exact_cc} checking CC payment(s) as Excluded transfers."
    set_flash(request, ok=msg)
    return RedirectResponse("/expenses/import", status_code=303)


@router.post("/backups/restore")
async def expenses_backup_restore(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    filename = fstr(form, "backup_filename")
    if not filename:
        set_flash(request, err="Missing backup filename.")
        return RedirectResponse("/expenses/import", status_code=303)
    try:
        # Take a safety backup of current state before restoring
        store.create_online_backup(label="pre-restore")
        restored = store.restore_online_backup(filename)
        set_flash(
            request,
            ok=f"Restored database from backup '{restored.name}'.",
        )
    except (ValueError, FileNotFoundError, OSError) as exc:
        set_flash(request, err=f"Backup restore failed: {exc}")
    return RedirectResponse("/expenses/import", status_code=303)
