"""Cash Flow Recurring Bills & Subscriptions route (`/expenses/recurring`)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from centsibility.domain.expenses.recurring import detect_recurring_series
from centsibility.web.deps import CsrfFormDep, StoreDep
from centsibility.web.forms import fstr, set_flash
from centsibility.web.templating import templates

router = APIRouter()


@router.get("/recurring", response_class=HTMLResponse)
def expenses_recurring_view(request: Request, store: StoreDep) -> Response:
    txs = store.list_bank_transactions()
    dismissed = store.list_dismissed_recurring_merchants()
    dismissed_keys = {key for key, _, _ in dismissed}
    report = detect_recurring_series(txs, dismissed_merchants=dismissed_keys)
    return templates.TemplateResponse(
        request,
        "expenses_recurring.html",
        {
            "report": report,
            "dismissed_merchants": dismissed,
        },
    )


@router.post("/recurring/dismiss")
async def expenses_recurring_dismiss(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    merchant = fstr(form, "merchant")
    if merchant and store.dismiss_recurring_merchant(merchant):
        set_flash(request, ok=f"Dismissed '{merchant}' from recurring bills.")
    else:
        set_flash(request, err="Could not dismiss merchant.")
    return RedirectResponse("/expenses/recurring", status_code=303)


@router.post("/recurring/restore")
async def expenses_recurring_restore(
    request: Request, form: CsrfFormDep, store: StoreDep
) -> Response:
    merchant_key = fstr(form, "merchant_key")
    merchant_label = fstr(form, "merchant_label") or merchant_key
    if merchant_key and store.restore_recurring_merchant(merchant_key):
        set_flash(request, ok=f"Restored '{merchant_label}' to recurring bill detection.")
    else:
        set_flash(request, err="Could not restore merchant.")
    return RedirectResponse("/expenses/recurring", status_code=303)
