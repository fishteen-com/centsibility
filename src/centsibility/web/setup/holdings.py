"""Setup Module 3 & 3B routes: Taxable Cost-Basis Lots and Retirement/Non-Taxable Holdings."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterable
from datetime import date
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from pydantic import ValidationError
from starlette.datastructures import UploadFile

from centsibility.config import TaxBucket
from centsibility.ingestion.brokerage_csv import (
    LotParseError,
    implied_prices_by_symbol,
    parse_brokerage_csv,
    parse_fidelity_paste,
)
from centsibility.ingestion.brokerage_registry import list_brokerage_formats
from centsibility.ingestion.positions_csv import (
    CASH_MONEY_MARKET_SYMBOLS,
    PositionParseError,
    parse_positions_csv,
)
from centsibility.ingestion.valuation import term_for
from centsibility.money import ONE, ZERO, quantize_cents
from centsibility.services.price_sync import refresh_holdings_prices
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import LotMergeSummary, UiPosition, UiTaxLot
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.forms import (
    fbool,
    format_validation_error,
    fstr,
    parse_date,
    parse_dec,
    read_bounded_upload,
    set_flash,
)
from centsibility.web.templating import templates

router = APIRouter()


def _build_import_preview_dict(
    *,
    account_id: str,
    account_name: str,
    remove_missing: bool,
    summary: LotMergeSummary,
    incoming_dicts: list[dict[str, Any]],
    warnings: Iterable[str],
    scope_symbol: str | None = None,
) -> dict[str, Any]:
    preview: dict[str, Any] = {
        "account_id": account_id,
        "account_name": account_name,
        "remove_missing": remove_missing,
        "added_count": summary.added,
        "updated_count": summary.updated,
        "removed_count": summary.removed,
        "unchanged_count": summary.unchanged,
        "incoming_count": len(incoming_dicts),
        "warnings": list(warnings),
        "payload_json": json.dumps(incoming_dicts),
    }
    if scope_symbol is not None:
        preview["scope_symbol"] = scope_symbol
    return preview


# ---------------------------------------------------------------------------
# Module 3: /setup/lots (Taxable Lots CRUD, CSV/Paste Diff Import, Live Prices)
# ---------------------------------------------------------------------------


def _build_lots_context(
    store: CentsibilityStore,
    *,
    account_filter: str | None = None,
    edit_lot_id: str | None = None,
    import_preview: dict[str, Any] | None = None,
) -> dict[str, Any]:
    accounts = store.list_accounts()
    taxable_accounts = [a for a in accounts if a.tax_bucket is TaxBucket.TAXABLE_BROKERAGE]
    account_names = {a.id: a.name for a in accounts}
    lots = store.list_lots(account_id=account_filter or None)
    today = date.today()

    enriched = []
    total_basis = ZERO
    total_value = ZERO
    est_annual_dividends = ZERO
    any_div_yield = False
    for lot in lots:
        gain = quantize_cents(lot.current_value_usd - lot.cost_basis_usd)
        term = term_for(lot.acquired_date, today)
        total_basis = quantize_cents(total_basis + lot.cost_basis_usd)
        total_value = quantize_cents(total_value + lot.current_value_usd)
        if lot.dividend_yield is not None:
            any_div_yield = True
            est_annual_dividends = quantize_cents(
                est_annual_dividends + lot.current_value_usd * lot.dividend_yield
            )
        enriched.append(
            {
                "lot": lot,
                "account_name": account_names.get(lot.account_id, lot.account_id),
                "gain_usd": gain,
                "term": term,
            }
        )

    weighted_div_yield = (
        (est_annual_dividends / total_value).quantize(Decimal("0.0001"))
        if (any_div_yield and total_value > ZERO)
        else None
    )

    return {
        "active_tab": "lots",
        "progress": store.get_setup_progress(),
        "taxable_accounts": taxable_accounts,
        "account_filter": account_filter or "",
        "rows": enriched,
        "total_basis": total_basis,
        "total_value": total_value,
        "total_gain": quantize_cents(total_value - total_basis),
        "est_annual_dividends": est_annual_dividends if any_div_yield else None,
        "weighted_div_yield": weighted_div_yield,
        "editing": store.get_lot(edit_lot_id) if edit_lot_id else None,
        "brokerage_formats": list_brokerage_formats(),
        "import_preview": import_preview,
    }


@router.get("/lots", response_class=HTMLResponse)
def setup_lots_view(
    request: Request,
    store: StoreDep,
    account_id: str | None = None,
    edit: str | None = None,
) -> Response:
    ctx = _build_lots_context(store, account_filter=account_id, edit_lot_id=edit)
    return templates.TemplateResponse(request, "setup_lots.html", ctx)


@router.post("/lots/save")
async def save_lot(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    try:
        account_id = fstr(form, "account_id")
        if store.get_account(account_id) is None:
            raise ValueError("Select a valid taxable brokerage account")
        lot_id = fstr(form, "lot_id") or f"lot_{uuid.uuid4().hex[:8]}"
        symbol = fstr(form, "symbol").upper()
        lot_number = fstr(form, "lot_number") or None
        acq = parse_date(fstr(form, "acquired_date"), "Acquired Date")
        assert acq is not None
        qty = parse_dec(fstr(form, "quantity"), "Quantity")
        basis = parse_dec(fstr(form, "cost_basis_usd"), "Cost Basis Total (USD)")
        price_raw = fstr(form, "current_price_usd")
        value_raw = fstr(form, "current_value_usd")

        price: Decimal | None = None
        if price_raw:
            price = parse_dec(price_raw, "Current Price (USD)")
        if value_raw:
            val = parse_dec(value_raw, "Current Value (USD)")
        elif price is not None:
            val = quantize_cents(qty * price)
        else:
            val = basis

        existing_lot = store.get_lot(lot_id)
        preserved_div = (
            existing_lot.dividend_yield
            if (existing_lot is not None and existing_lot.symbol.upper() == symbol)
            else next(
                (
                    other.dividend_yield
                    for other in store.list_lots()
                    if other.symbol.upper() == symbol and other.dividend_yield is not None
                ),
                None,
            )
        )
        lot = UiTaxLot(
            id=lot_id,
            account_id=account_id,
            symbol=symbol,
            lot_number=lot_number,
            acquired_date=acq,
            quantity=qty,
            cost_basis_usd=basis,
            current_price_usd=price,
            current_value_usd=val,
            dividend_yield=preserved_div,
        )
        saved_lot, action = store.upsert_lot_dedup(lot)
        store.touch_account_synced(saved_lot.account_id, source="lots")
        if action == "deduplicated":
            set_flash(
                request,
                ok=(
                    f"Matched existing lot for {saved_lot.symbol} "
                    "— updated in place instead of creating a duplicate."
                ),
            )
        else:
            set_flash(request, ok=f"Saved lot for {saved_lot.symbol} ({saved_lot.quantity} sh).")
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Lot error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/lots", status_code=303)


@router.post("/lots/{lot_id}/delete")
async def delete_lot(
    request: Request, lot_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    if store.delete_lot(lot_id):
        set_flash(request, ok="Deleted tax lot.")
    return RedirectResponse("/setup/lots", status_code=303)


@router.post("/lots/import/preview", response_class=HTMLResponse)
async def preview_lot_import(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    try:
        account_id = fstr(form, "account_id")
        acct = store.get_account(account_id)
        if acct is None:
            raise ValueError("Select a taxable brokerage account to import into")
        source = fstr(form, "import_source", "csv")
        remove_missing = fbool(form, "remove_missing")
        scope_symbol: str | None = None
        today = date.today()

        if source == "paste":
            paste_text = fstr(form, "paste_text")
            symbol = fstr(form, "paste_symbol").upper()
            if not symbol:
                raise ValueError("Ticker Symbol is required for Fidelity paste import")
            if not paste_text:
                raise ValueError("Paste Fidelity lot table text before previewing")
            parsed = parse_fidelity_paste(paste_text, symbol=symbol, today=today)
            scope_symbol = symbol
        else:
            upload = form.get("csv_file")
            if not isinstance(upload, UploadFile):
                raise ValueError("Choose a brokerage CSV file to upload")
            raw_bytes = await read_bounded_upload(upload, label="Brokerage CSV")
            if not raw_bytes:
                raise ValueError("Uploaded CSV file is empty")
            csv_text = raw_bytes.decode("utf-8-sig", errors="replace")
            fmt_id = fstr(form, "brokerage_format", "auto")
            default_sym = fstr(form, "csv_default_symbol").upper() or None
            parsed = parse_brokerage_csv(csv_text, fmt_id, today=today, default_symbol=default_sym)
            if parsed.detected_symbol:
                scope_symbol = parsed.detected_symbol

        implied_prices = implied_prices_by_symbol(parsed.lots)
        incoming_models: list[UiTaxLot] = []
        incoming_dicts: list[dict[str, Any]] = []
        for idx, p_lot in enumerate(parsed.lots, start=1):
            price = implied_prices.get(p_lot.symbol.upper())
            val = (
                p_lot.current_value
                if p_lot.current_value is not None
                else (
                    quantize_cents(p_lot.quantity * price)
                    if price is not None
                    else p_lot.cost_basis_total
                )
            )
            item = {
                "id": f"imp_{idx}_{uuid.uuid4().hex[:6]}",
                "account_id": account_id,
                "symbol": p_lot.symbol.upper(),
                "lot_number": p_lot.lot_number,
                "acquired_date": p_lot.acquired_on.isoformat(),
                "quantity": str(p_lot.quantity),
                "cost_basis_usd": str(quantize_cents(p_lot.cost_basis_total)),
                "current_price_usd": str(price) if price is not None else None,
                "current_value_usd": str(quantize_cents(val)),
            }
            incoming_dicts.append(item)
            incoming_models.append(UiTaxLot.model_validate(item))

        summary = store.preview_merge_account_lots(
            account_id,
            incoming_models,
            scope_symbol=scope_symbol,
            remove_missing=remove_missing,
        )
        preview = _build_import_preview_dict(
            account_id=account_id,
            account_name=acct.name,
            remove_missing=remove_missing,
            summary=summary,
            incoming_dicts=incoming_dicts,
            warnings=parsed.warnings,
            scope_symbol=scope_symbol or "",
        )
        ctx = _build_lots_context(store, account_filter=account_id, import_preview=preview)
        return templates.TemplateResponse(request, "setup_lots.html", ctx)
    except (ValueError, LotParseError, ValidationError) as exc:
        set_flash(request, err=f"Import preview failed: {format_validation_error(exc)}")
        return RedirectResponse("/setup/lots", status_code=303)


@router.post("/lots/import/commit")
async def commit_lot_import(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    try:
        account_id = fstr(form, "account_id")
        scope_symbol = fstr(form, "scope_symbol") or None
        remove_missing = fbool(form, "remove_missing")
        raw_items = json.loads(fstr(form, "payload_json"))
        if not isinstance(raw_items, list):
            raise ValueError("Invalid import payload")
        lots = [UiTaxLot.model_validate(item) for item in raw_items]
        summary = store.merge_account_lots(
            account_id,
            lots,
            scope_symbol=scope_symbol,
            remove_missing=remove_missing,
        )
        set_flash(
            request,
            ok=(
                f"Merged lots: +{summary.added} added, ~{summary.updated} updated, "
                f"{summary.unchanged} unchanged, -{summary.removed} removed."
            ),
        )
    except (ValueError, ValidationError, json.JSONDecodeError) as exc:
        set_flash(request, err=f"Import commit failed: {format_validation_error(exc)}")
    return RedirectResponse("/setup/lots", status_code=303)


@router.post("/lots/refresh-prices")
async def refresh_lot_prices(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    _ = form
    provider = getattr(request.app.state, "price_provider", None)
    res = await refresh_holdings_prices(
        store, provider=provider, include_lots=True, include_positions=False
    )
    if not res.had_holdings:
        set_flash(request, err="Add at least one tax lot before refreshing market prices.")
    elif res.lots_updated:
        t_word = "ticker" if res.tickers_matched == 1 else "tickers"
        l_word = "lot" if res.lots_updated == 1 else "lots"
        div_note = " & synced trailing dividend yields" if res.yields_updated else ""
        set_flash(
            request,
            ok=(
                f"Refreshed live prices for {res.tickers_matched} {t_word} "
                f"({res.lots_updated} {l_word}){div_note}."
            ),
        )
    else:
        set_flash(request, err="No live quotes returned for current lot tickers.")
    return RedirectResponse("/setup/lots", status_code=303)


# ---------------------------------------------------------------------------
# Module 3B: /setup/positions (Retirement & Non-Taxable Holdings)
# ---------------------------------------------------------------------------


def _build_positions_context(
    store: CentsibilityStore,
    *,
    account_filter: str | None = None,
    edit_position_id: str | None = None,
    import_preview: dict[str, Any] | None = None,
) -> dict[str, Any]:
    accounts = store.list_accounts()
    eligible_accounts = [a for a in accounts if a.tax_bucket is not TaxBucket.TAXABLE_BROKERAGE]
    acct_map = {a.id: a for a in accounts}
    positions = store.list_positions(account_id=account_filter or None)

    rows = []
    total_value = ZERO
    tracked_accounts: set[str] = set()
    unique_tickers: set[str] = set()
    for pos in positions:
        acct = acct_map.get(pos.account_id)
        total_value = quantize_cents(total_value + pos.current_value_usd)
        tracked_accounts.add(pos.account_id)
        unique_tickers.add(pos.symbol.upper())
        rows.append(
            {
                "position": pos,
                "account_name": acct.name if acct else pos.account_id,
                "tax_bucket": acct.tax_bucket.value if acct else "",
            }
        )

    return {
        "active_tab": "positions",
        "progress": store.get_setup_progress(),
        "eligible_accounts": eligible_accounts,
        "account_filter": account_filter or "",
        "rows": rows,
        "total_value": total_value,
        "accounts_tracked_count": len(tracked_accounts),
        "unique_tickers_count": len(unique_tickers),
        "editing": store.get_position(edit_position_id) if edit_position_id else None,
        "import_preview": import_preview,
    }


@router.get("/positions", response_class=HTMLResponse)
def setup_positions_view(
    request: Request,
    store: StoreDep,
    account_id: str | None = None,
    edit: str | None = None,
) -> Response:
    ctx = _build_positions_context(store, account_filter=account_id, edit_position_id=edit)
    return templates.TemplateResponse(request, "setup_positions.html", ctx)


@router.post("/positions/save")
async def save_position(request: Request, form: CsrfFormDep, store: StoreDep) -> Response:
    try:
        account_id = fstr(form, "account_id")
        acct = store.get_account(account_id)
        if acct is None or acct.tax_bucket is TaxBucket.TAXABLE_BROKERAGE:
            raise ValueError(
                "Select a valid retirement, HSA, or cash account "
                "(use Taxable Lots for taxable brokerage accounts)"
            )
        pos_id = fstr(form, "position_id") or f"pos_{uuid.uuid4().hex[:8]}"
        raw_ticker = fstr(form, "symbol").upper().rstrip("*").strip()
        raw_label = fstr(form, "holding_label").strip()
        if raw_ticker:
            symbol = raw_ticker
        elif raw_label:
            symbol = raw_label.upper()
        else:
            symbol = "MANUAL HOLDING"

        qty_raw = fstr(form, "quantity")
        price_raw = fstr(form, "current_price_usd")
        value_raw = fstr(form, "current_value_usd")

        price: Decimal | None = None
        if price_raw:
            price = parse_dec(price_raw, "Current Price (USD)")
        elif symbol in CASH_MONEY_MARKET_SYMBOLS:
            price = ONE

        if qty_raw:
            qty = parse_dec(qty_raw, "Shares / Quantity")
        elif value_raw:
            qty = ONE
        else:
            raise ValueError("Enter Shares / Quantity or Current Market Value (USD)")

        if value_raw:
            val = parse_dec(value_raw, "Current Market Value (USD)")
            if price is None and qty > ZERO and val > ZERO:
                price = (val / qty).quantize(Decimal("0.0001"))
        elif price is not None:
            val = quantize_cents(qty * price)
        else:
            val = ZERO

        pos = UiPosition(
            id=pos_id,
            account_id=account_id,
            symbol=symbol,
            quantity=qty,
            current_price_usd=price,
            current_value_usd=val,
        )
        saved_pos, action = store.upsert_position_dedup(pos)
        store.touch_account_synced(saved_pos.account_id, source="holdings")
        if action == "deduplicated":
            set_flash(
                request,
                ok=f"Updated existing holding for {saved_pos.symbol} ({saved_pos.quantity} sh).",
            )
        else:
            set_flash(
                request,
                ok=f"Saved holding for {saved_pos.symbol} ({saved_pos.quantity} sh).",
            )
    except (ValueError, ValidationError) as exc:
        set_flash(request, err=f"Holding error: {format_validation_error(exc)}")

    return RedirectResponse("/setup/positions", status_code=303)


@router.post("/positions/{position_id}/delete")
async def delete_position(
    request: Request, position_id: str, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    if store.delete_position(position_id):
        set_flash(request, ok="Deleted retirement holding.")
    return RedirectResponse("/setup/positions", status_code=303)


@router.post("/positions/import/preview", response_class=HTMLResponse)
async def preview_position_import(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    try:
        account_id = fstr(form, "account_id")
        acct = store.get_account(account_id)
        if acct is None or acct.tax_bucket is TaxBucket.TAXABLE_BROKERAGE:
            raise ValueError("Select a non-taxable account to import positions into")
        remove_missing = fbool(form, "remove_missing")
        csv_acct_filter = fstr(form, "csv_account_filter") or None

        upload = form.get("csv_file")
        if not isinstance(upload, UploadFile):
            raise ValueError("Choose a brokerage Positions CSV file to upload")
        raw_bytes = await read_bounded_upload(upload, label="Positions CSV")
        if not raw_bytes:
            raise ValueError("Uploaded CSV file is empty")
        csv_text = raw_bytes.decode("utf-8-sig", errors="replace")

        parsed = parse_positions_csv(csv_text, account_filter=csv_acct_filter)
        incoming_models: list[UiPosition] = []
        incoming_dicts: list[dict[str, Any]] = []
        for idx, p_pos in enumerate(parsed.positions, start=1):
            item = {
                "id": f"pimp_{idx}_{uuid.uuid4().hex[:6]}",
                "account_id": account_id,
                "symbol": p_pos.symbol.upper(),
                "quantity": str(p_pos.quantity),
                "current_price_usd": (
                    str(p_pos.current_price_usd) if p_pos.current_price_usd is not None else None
                ),
                "current_value_usd": str(quantize_cents(p_pos.current_value_usd)),
            }
            incoming_dicts.append(item)
            incoming_models.append(UiPosition.model_validate(item))

        summary = store.preview_merge_account_positions(
            account_id, incoming_models, remove_missing=remove_missing
        )
        preview = _build_import_preview_dict(
            account_id=account_id,
            account_name=acct.name,
            remove_missing=remove_missing,
            summary=summary,
            incoming_dicts=incoming_dicts,
            warnings=parsed.warnings,
        )
        ctx = _build_positions_context(store, account_filter=account_id, import_preview=preview)
        return templates.TemplateResponse(request, "setup_positions.html", ctx)
    except (ValueError, PositionParseError, ValidationError) as exc:
        set_flash(
            request, err=f"Positions import preview failed: {format_validation_error(exc)}"
        )
        return RedirectResponse("/setup/positions", status_code=303)


@router.post("/positions/import/commit")
async def commit_position_import(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    try:
        account_id = fstr(form, "account_id")
        remove_missing = fbool(form, "remove_missing")
        raw_items = json.loads(fstr(form, "payload_json"))
        if not isinstance(raw_items, list):
            raise ValueError("Invalid positions payload")
        positions = [UiPosition.model_validate(item) for item in raw_items]
        summary = store.merge_account_positions(
            account_id, positions, remove_missing=remove_missing
        )
        set_flash(
            request,
            ok=(
                f"Merged holdings: +{summary.added} added, ~{summary.updated} updated, "
                f"{summary.unchanged} unchanged, -{summary.removed} removed."
            ),
        )
    except (ValueError, ValidationError, json.JSONDecodeError) as exc:
        set_flash(
            request, err=f"Positions import commit failed: {format_validation_error(exc)}"
        )
    return RedirectResponse("/setup/positions", status_code=303)


@router.post("/positions/refresh-prices")
async def refresh_position_prices(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    _ = form
    provider = getattr(request.app.state, "price_provider", None)
    res = await refresh_holdings_prices(
        store, provider=provider, include_lots=False, include_positions=True
    )
    if not res.had_holdings:
        set_flash(request, err="Add at least one retirement holding before refreshing prices.")
    elif res.positions_updated:
        set_flash(
            request,
            ok=(
                f"Refreshed live prices for {res.tickers_matched} ticker(s) "
                f"({res.positions_updated} holdings)."
            ),
        )
    else:
        set_flash(request, err="No live quotes returned for current retirement tickers.")
    return RedirectResponse("/setup/positions", status_code=303)
