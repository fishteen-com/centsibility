"""Authenticated FastAPI routes for Centsibility."""

from __future__ import annotations

import contextlib
import html
import json
import os
import re
import secrets
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from centsibility.config import PropertyType, TaxBucket
from centsibility.domain.real_estate import compute_monthly_housing_summary
from centsibility.domain.withdrawal_planner import (
    WithdrawalPlanStrategy,
    plan_cash_buffer_withdrawal,
)
from centsibility.export.workbook import export_ledger_csv_bytes, export_workbook_bytes
from centsibility.money import ZERO, parse_number, quantize_cents
from centsibility.security.auth import (
    LoginRateLimiter,
    hash_passphrase,
    load_secret,
    verify_passphrase,
)
from centsibility.security.csrf import require_csrf, rotate_csrf_token
from centsibility.storage.db import CentsibilityStore
from centsibility.web.api_routes import (
    has_configured_passphrase,
    seed_synthetic_demo_store,
)
from centsibility.web.dashboard_summary import build_dashboard_summary
from centsibility.web.forms import (
    MEDIA_TYPE_CSV,
    MEDIA_TYPE_XLSX,
    download_response,
    set_flash,
)
from centsibility.web.service import ScenarioOverrides, compute_plan_bundle
from centsibility.web.templating import fmt_plural, templates

router = APIRouter()

ALLOWED_REDIRECT_PATHS = frozenset(
    {
        "/",
        "/portfolio",
        "/real-estate",
        "/withdrawals",
        "/ledger",
        "/mortgage",
        "/foreign-rental",
        "/aca-roth",
        "/simulations",
        "/methodology",
    }
)


def _scenario_from_session(request: Request) -> ScenarioOverrides:
    raw = request.session.get("scenario", {})
    if not isinstance(raw, dict):
        return ScenarioOverrides()
    payoff_raw = raw.get("primary_payoff_year")
    payoff_year = int(payoff_raw) if isinstance(payoff_raw, int) else None
    sell_raw = raw.get("sell_home_year")
    sell_year = int(sell_raw) if isinstance(sell_raw, int) else None
    post_rent_raw = raw.get("post_sale_monthly_housing_usd")
    post_rent = (
        _parse_optional_money(str(post_rent_raw), default=ZERO) or ZERO
        if post_rent_raw is not None
        else ZERO
    )
    sell_cost_raw = raw.get("selling_cost_pct")
    sell_cost = (
        _parse_optional_money(str(sell_cost_raw), default=Decimal("0.06")) or Decimal("0.06")
        if sell_cost_raw is not None
        else Decimal("0.06")
    )
    lot_strat_raw = raw.get("lot_strategy")
    lot_strat = (
        str(lot_strat_raw).strip()
        if isinstance(lot_strat_raw, str) and lot_strat_raw.strip()
        else None
    )
    buf_raw = raw.get("cash_buffer_months", 0)
    buf_months = max(0, min(60, int(buf_raw))) if isinstance(buf_raw, int) else 0
    return ScenarioOverrides(
        enhanced_8_5_cap=bool(raw.get("enhanced_8_5_cap", False)),
        primary_payoff_year=payoff_year,
        fx_volatility=bool(raw.get("fx_volatility", True)),
        sell_home_year=sell_year,
        post_sale_monthly_housing_usd=max(ZERO, post_rent),
        selling_cost_pct=min(Decimal("0.25"), max(ZERO, sell_cost)),
        lot_strategy=lot_strat,
        cash_buffer_months=buf_months,
    )


def _secrets_dir() -> Path:
    return Path(os.environ.get("SECRETS_DIR", "/run/secrets"))


@router.get("/login", response_class=HTMLResponse)
def login_form(request: Request) -> Response:
    if request.session.get("authenticated"):
        return RedirectResponse("/", status_code=303)
    first_run = not has_configured_passphrase()
    return templates.TemplateResponse(
        request, "login.html", {"error": None, "first_run": first_run}
    )


@router.post("/login/setup")
def login_first_run_setup(
    request: Request,
    passphrase: Annotated[str, Form()] = "",
    confirm_passphrase: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    require_csrf(request, csrf_token)
    if has_configured_passphrase():
        return RedirectResponse("/login", status_code=303)
    if len(passphrase) < 8:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Passphrase must be at least 8 characters.", "first_run": True},
            status_code=400,
        )
    if passphrase != confirm_passphrase:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Passphrases do not match.", "first_run": True},
            status_code=400,
        )
    store = CentsibilityStore()
    store.set_auth_value("ui_passphrase_hash", hash_passphrase(passphrase))
    request.session.clear()
    request.session["authenticated"] = True
    rotate_csrf_token(request)
    set_flash(request, ok="Household passphrase created. Welcome to Centsibility!")
    return RedirectResponse("/", status_code=303)


@router.post("/login")
def login_submit(
    request: Request,
    passphrase: Annotated[str, Form()] = "",
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    require_csrf(request, csrf_token)
    limiter: LoginRateLimiter = request.app.state.rate_limiter
    client_ip = request.client.host if request.client else "unknown"

    if not limiter.reserve(client_ip):
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "error": "Too many failed attempts. Please wait 15 minutes and try again.",
                "first_run": False,
            },
            status_code=429,
        )

    stored_hash = load_secret(_secrets_dir(), "ui_passphrase_hash")
    if stored_hash is None:
        with contextlib.suppress(Exception):
            stored_hash = CentsibilityStore().get_auth_value("ui_passphrase_hash")
    if not verify_passphrase(stored_hash, passphrase):
        return templates.TemplateResponse(
            request,
            "login.html",
            {"error": "Invalid passphrase.", "first_run": False},
            status_code=401,
        )

    limiter.reset(client_ip)
    request.session.clear()
    request.session["authenticated"] = True
    rotate_csrf_token(request)
    return RedirectResponse("/", status_code=303)


@router.post("/demo/load")
def load_demo_household_form(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    require_csrf(request, csrf_token)
    store = CentsibilityStore()
    seed_synthetic_demo_store(store)
    set_flash(
        request,
        ok=(
            "Loaded synthetic sample household (Denver, CO). "
            "Explore any page or clear it anytime from the top banner."
        ),
    )
    return RedirectResponse("/", status_code=303)


@router.post("/demo/clear")
def clear_demo_household_form(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    require_csrf(request, csrf_token)
    store = CentsibilityStore()
    store.clear_household_data()
    request.session.pop("scenario", None)
    set_flash(
        request,
        ok=(
            "Sample test data cleared. "
            "Follow the setup checklist below to add your own household data."
        ),
    )
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
def logout_submit(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
) -> Response:
    require_csrf(request, csrf_token)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.post("/scenarios/update")
def update_scenario(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    next_path: Annotated[str, Form()] = "/withdrawals",
    enhanced_8_5_cap: Annotated[str | None, Form()] = None,
    primary_payoff_year: Annotated[str | None, Form()] = None,
    fx_volatility: Annotated[str | None, Form()] = None,
    sell_home_year: Annotated[str | None, Form()] = None,
    post_sale_monthly_housing_usd: Annotated[str | None, Form()] = None,
    selling_cost_pct: Annotated[str | None, Form()] = None,
    lot_strategy: Annotated[str | None, Form()] = None,
    cash_buffer_months: Annotated[str | None, Form()] = None,
) -> Response:
    require_csrf(request, csrf_token)
    current = _scenario_from_session(request)

    new_8_5 = (
        enhanced_8_5_cap.lower() == "true"
        if enhanced_8_5_cap is not None
        else current.enhanced_8_5_cap
    )
    new_fx = fx_volatility.lower() == "true" if fx_volatility is not None else current.fx_volatility

    new_payoff = current.primary_payoff_year
    if primary_payoff_year is not None:
        cleaned = primary_payoff_year.strip()
        if cleaned == "":
            new_payoff = None
        elif cleaned.isdigit() and 2024 <= int(cleaned) <= 2100:
            new_payoff = int(cleaned)

    new_sell = current.sell_home_year
    if sell_home_year is not None:
        cleaned_s = sell_home_year.strip()
        if cleaned_s == "":
            new_sell = None
        elif cleaned_s.isdigit() and 2024 <= int(cleaned_s) <= 2100:
            new_sell = int(cleaned_s)

    new_post_rent = current.post_sale_monthly_housing_usd
    if post_sale_monthly_housing_usd is not None:
        parsed_rent = _parse_optional_money(post_sale_monthly_housing_usd, default=ZERO)
        if parsed_rent is not None and parsed_rent >= ZERO:
            new_post_rent = quantize_cents(parsed_rent)

    new_sell_cost = current.selling_cost_pct
    if selling_cost_pct is not None and selling_cost_pct.strip():
        parsed_pct = _parse_optional_money(selling_cost_pct.strip().rstrip("%"), default=None)
        if parsed_pct is not None and ZERO <= parsed_pct <= Decimal("25"):
            new_sell_cost = parsed_pct / Decimal("100") if parsed_pct > Decimal("1") else parsed_pct

    new_lot_strat = current.lot_strategy
    if lot_strategy is not None:
        cleaned_ls = lot_strategy.strip()
        with contextlib.suppress(ValueError):
            new_lot_strat = WithdrawalPlanStrategy(cleaned_ls).value if cleaned_ls else None

    new_buf_months = current.cash_buffer_months
    if cash_buffer_months is not None:
        cleaned_buf = cash_buffer_months.strip()
        if cleaned_buf == "":
            new_buf_months = 0
        elif cleaned_buf.isdigit():
            new_buf_months = max(0, min(60, int(cleaned_buf)))

    request.session["scenario"] = {
        "enhanced_8_5_cap": new_8_5,
        "primary_payoff_year": new_payoff,
        "fx_volatility": new_fx,
        "sell_home_year": new_sell,
        "post_sale_monthly_housing_usd": str(new_post_rent),
        "selling_cost_pct": str(new_sell_cost),
        "lot_strategy": new_lot_strat,
        "cash_buffer_months": new_buf_months,
    }
    target = next_path if next_path in ALLOWED_REDIRECT_PATHS else "/"
    return RedirectResponse(target, status_code=303)


@router.post("/scenarios/reset")
def reset_scenario(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    next_path: Annotated[str, Form()] = "/",
) -> Response:
    require_csrf(request, csrf_token)
    request.session.pop("scenario", None)
    target = next_path if next_path in ALLOWED_REDIRECT_PATHS else "/"
    return RedirectResponse(target, status_code=303)


@router.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> Response:
    scenario = _scenario_from_session(request)
    bundle = compute_plan_bundle(scenario)
    readiness = request.app.state.inspect_readiness()
    summary = (
        build_dashboard_summary(bundle, store=CentsibilityStore(), scenario=scenario)
        if bundle.deterministic is not None
        else None
    )
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "bundle": bundle,
            "scenario": scenario,
            "readiness": readiness,
            "summary": summary,
        },
    )


def _parse_optional_money(raw: str | None, default: Decimal | None = None) -> Decimal | None:
    if raw is None or not raw.strip():
        return default
    try:
        val = parse_number(raw.strip())
    except ValueError:
        return default
    return val if val.is_finite() else default


def _render_unified_plan_view(
    request: Request,
    *,
    preset: str,
    target_months: str = "18",
    custom_raise: str = "",
    sale_date: str = "",
    strategy: str | None = None,
    priority_symbol: str = "",
    ytd_ordinary: str | None = None,
    ytd_ltcg: str | None = None,
    gross_up: str | None = None,
    submitted: str = "",
) -> Response:
    store = CentsibilityStore()
    profile = store.get_profile()
    raw_accounts = store.list_accounts()
    positions_by_acct = store.positions_value_by_account()
    accounts = [
        a.model_copy(update={"balance_usd": positions_by_acct[a.id]})
        if a.id in positions_by_acct
        else a
        for a in raw_accounts
    ]
    lots = store.list_lots()
    spending = store.get_spending()

    try:
        months_int = max(0, min(60, int(target_months.strip() or "18")))
    except ValueError:
        months_int = 18

    custom_dec = _parse_optional_money(custom_raise, default=None)

    parsed_date: date | None = None
    if sale_date.strip():
        try:
            parsed_date = date.fromisoformat(sale_date.strip())
        except ValueError:
            parsed_date = None

    scenario = _scenario_from_session(request)
    raw_strategy = (
        strategy
        if (strategy is not None and strategy.strip())
        else (scenario.lot_strategy or WithdrawalPlanStrategy.TAX_ACA_OPTIMIZED.value)
    )
    try:
        strat_enum = WithdrawalPlanStrategy(raw_strategy)
    except ValueError:
        strat_enum = WithdrawalPlanStrategy.TAX_ACA_OPTIMIZED

    # Sync chosen lot strategy to the multi-year simulation & session when explicitly submitted
    if strategy is not None and strategy.strip():
        scenario = ScenarioOverrides(
            enhanced_8_5_cap=scenario.enhanced_8_5_cap,
            primary_payoff_year=scenario.primary_payoff_year,
            fx_volatility=scenario.fx_volatility,
            sell_home_year=scenario.sell_home_year,
            post_sale_monthly_housing_usd=scenario.post_sale_monthly_housing_usd,
            selling_cost_pct=scenario.selling_cost_pct,
            lot_strategy=strat_enum.value,
            cash_buffer_months=scenario.cash_buffer_months,
        )
        if submitted == "1":
            sess_sc = dict(request.session.get("scenario", {}))
            sess_sc["lot_strategy"] = strat_enum.value
            request.session["scenario"] = sess_sc

    bundle = compute_plan_bundle(scenario)

    # Fix-it #4: Pre-fill estimated Year 1 uncontrollable MAGI when user hasn't entered overrides
    modeled_uncontrollable_ord = ZERO
    if bundle.deterministic and bundle.deterministic.rows:
        r0 = bundle.deterministic.rows[0]
        s0 = r0.solve_result
        modeled_uncontrollable_ord = quantize_cents(
            s0.inflow_earned_income_usd
            + s0.inflow_social_security_usd
            + s0.inflow_treasury_interest_usd
            + s0.inflow_qualified_dividends_usd
            + s0.inflow_ordinary_dividends_usd
            + s0.inflow_muni_interest_usd
            + s0.withdrawal_traditional_mandatory_usd
            + max(ZERO, r0.foreign_rental_sched_e_fed_usd)
            + max(ZERO, r0.sec988_fx_gain_loss_usd)
        )

    if ytd_ordinary is not None and ytd_ordinary.strip():
        ytd_ord_dec = _parse_optional_money(ytd_ordinary, default=ZERO) or ZERO
    else:
        ytd_ord_dec = modeled_uncontrollable_ord
    ytd_ltcg_dec = _parse_optional_money(ytd_ltcg, default=ZERO) or ZERO

    if submitted == "1":
        gross_up_flag = bool(gross_up and gross_up.lower() in {"1", "true", "on", "yes"})
    elif gross_up is not None:
        gross_up_flag = gross_up.lower() in {"1", "true", "on", "yes"}
    else:
        gross_up_flag = True

    cleaned_prio = priority_symbol.strip().upper() or None
    plan = plan_cash_buffer_withdrawal(
        profile=profile,
        accounts=accounts,
        lots=lots,
        spending=spending,
        target_buffer_months=months_int,
        custom_raise_usd=custom_dec,
        sale_date=parsed_date,
        strategy=strat_enum,
        priority_symbol=cleaned_prio,
        ytd_ordinary_income_usd=max(ZERO, ytd_ord_dec),
        ytd_ltcg_usd=max(ZERO, ytd_ltcg_dec),
        gross_up_for_tax=gross_up_flag,
    )

    available_symbols = sorted({lot.symbol.upper() for lot in lots if lot.quantity > ZERO})
    cash_accounts = [a for a in accounts if a.tax_bucket is TaxBucket.CASH_TREASURY]
    trades_json = json.dumps(
        [{"lot_id": t.lot_id, "shares_to_sell": str(t.shares_to_sell)} for t in plan.trades]
    )
    # S2: One-time idempotency nonce prevents double-submitting a sale ticket
    sale_nonce = secrets.token_hex(16)

    ticket_open = preset == "withdrawals" and bool(
        submitted == "1"
        or custom_raise.strip()
        or priority_symbol.strip()
        or "strategy" in request.query_params
    )

    return templates.TemplateResponse(
        request,
        "withdrawals.html",
        {
            "plan": plan,
            "bundle": bundle,
            "scenario": scenario,
            "preset": preset,
            "ticket_open": ticket_open,
            "available_symbols": available_symbols,
            "cash_accounts": cash_accounts,
            "trades_json": trades_json,
            "sale_nonce": sale_nonce,
            "modeled_uncontrollable_ord": modeled_uncontrollable_ord,
            "params": {
                "target_months": months_int,
                "custom_raise": custom_raise.strip(),
                "ytd_ordinary": str(ytd_ord_dec),
                "ytd_ltcg": str(ytd_ltcg_dec),
            },
        },
    )


@router.get("/withdrawals", response_class=HTMLResponse)
def withdrawals_view(
    request: Request,
    target_months: str = "18",
    custom_raise: str = "",
    sale_date: str = "",
    strategy: str | None = None,
    priority_symbol: str = "",
    ytd_ordinary: str | None = None,
    ytd_ltcg: str | None = None,
    gross_up: str | None = None,
    submitted: str = "",
) -> Response:
    return _render_unified_plan_view(
        request,
        preset="withdrawals",
        target_months=target_months,
        custom_raise=custom_raise,
        sale_date=sale_date,
        strategy=strategy,
        priority_symbol=priority_symbol,
        ytd_ordinary=ytd_ordinary,
        ytd_ltcg=ytd_ltcg,
        gross_up=gross_up,
        submitted=submitted,
    )


@router.post("/withdrawals/record-sale")
def record_withdrawal_sale(
    request: Request,
    csrf_token: Annotated[str, Form()] = "",
    trades_json: Annotated[str, Form()] = "[]",
    net_cash_usd: Annotated[str, Form()] = "0",
    cash_account_id: Annotated[str, Form()] = "",
    sale_nonce: Annotated[str, Form()] = "",
) -> Response:
    require_csrf(request, csrf_token)
    store = CentsibilityStore()
    try:
        raw_trades = json.loads(trades_json)
        if not isinstance(raw_trades, list) or not raw_trades:
            raise ValueError("No trades selected to record.")

        net_cash = _parse_optional_money(net_cash_usd, default=None)
        if net_cash is None or net_cash < ZERO:
            raise ValueError("Invalid net cash amount.")

        parsed_trades: list[tuple[str, Decimal]] = []
        for entry in raw_trades:
            if not isinstance(entry, dict):
                raise ValueError("Malformed trade payload.")
            lot_id = str(entry.get("lot_id", "")).strip()
            shares_raw = str(entry.get("shares_to_sell", "")).strip()
            shares = _parse_optional_money(shares_raw, default=None)
            if not lot_id or shares is None or shares <= ZERO:
                raise ValueError("Invalid lot or share count in trade payload.")
            parsed_trades.append((lot_id, shares))

        lots_deleted, lots_trimmed, acct_name, already_recorded = store.record_executed_sale(
            trades=parsed_trades,
            cash_account_id=cash_account_id.strip(),
            net_cash_usd=net_cash,
            nonce=sale_nonce.strip() or None,
        )
        if already_recorded:
            closed_txt = fmt_plural(lots_deleted, "lot")
            trimmed_txt = fmt_plural(lots_trimmed, "lot")
            set_flash(
                request,
                ok=(
                    f"This sale ticket was already recorded (closed {closed_txt}, "
                    f"trimmed {trimmed_txt}) — duplicate submission ignored."
                ),
            )
        else:
            set_flash(
                request,
                ok=(
                    f"Recorded sale: closed {fmt_plural(lots_deleted, 'lot')}, "
                    f"trimmed {fmt_plural(lots_trimmed, 'lot')}, "
                    f"and credited ${net_cash:,.2f} to '{acct_name}'."
                ),
            )
    except (ValueError, json.JSONDecodeError) as exc:
        set_flash(request, err=f"Could not record sale: {exc}")

    return RedirectResponse("/withdrawals", status_code=303)


@router.get("/ledger", response_class=HTMLResponse)
def ledger_view(request: Request) -> Response:
    return _render_unified_plan_view(request, preset="ledger")


@router.get("/real-estate", response_class=HTMLResponse)
def real_estate_hub_view(request: Request) -> Response:
    scenario = _scenario_from_session(request)
    bundle = compute_plan_bundle(scenario)
    cfg = bundle.config
    housing_summary = (
        compute_monthly_housing_summary(
            cfg.primary_residence_ca,
            cfg.foreign_rental_properties,
        )
        if cfg is not None
        else None
    )

    property_cards: list[dict[str, object]] = []
    total_val = ZERO
    total_debt = ZERO
    total_monthly_pmt = ZERO
    has_foreign_rentals = False
    has_any_rentals = False

    if cfg is not None:
        # 1. Generic v2 properties (Primary, Second Home, US Rental, Foreign Rental, Land)
        for prop in cfg.properties:
            if not prop.enabled:
                continue
            spot = (
                prop.fx_assumptions.spot_usd_per_native
                if prop.fx_assumptions is not None
                else prop.acquisition_fx_usd_per_native
            )
            val_usd = quantize_cents(prop.current_market_value_native * spot)
            debt_usd = quantize_cents(
                sum((ln.current_balance * spot for ln in prop.loans if ln.enabled), ZERO)
            )
            pmt_usd = quantize_cents(
                sum((ln.monthly_payment * spot for ln in prop.loans if ln.enabled), ZERO)
            )
            eq_usd = quantize_cents(max(ZERO, val_usd - debt_usd))
            total_val = quantize_cents(total_val + val_usd)
            total_debt = quantize_cents(total_debt + debt_usd)
            total_monthly_pmt = quantize_cents(total_monthly_pmt + pmt_usd)
            if prop.property_type.value in ("us_rental", "foreign_rental"):
                has_any_rentals = True
            if prop.property_type.value == "foreign_rental":
                has_foreign_rentals = True
            loan_summary = ", ".join(
                f"{ln.name} ({ln.interest_rate_annual * Decimal('100'):.2f}%)"
                for ln in prop.loans
                if ln.enabled
            )
            property_cards.append(
                {
                    "name": prop.name,
                    "type_label": prop.property_type.value.replace("_", " ").title(),
                    "location": f"{prop.state_code or prop.country_code} · {prop.native_currency}",
                    "value_usd": val_usd,
                    "debt_usd": debt_usd,
                    "equity_usd": eq_usd,
                    "monthly_payment_usd": pmt_usd,
                    "planned_sale_year": (
                        prop.planned_sale_date.year if prop.planned_sale_date else None
                    ),
                    "note": loan_summary or "Owned free & clear",
                }
            )

        # 2. Legacy CA Primary Residence (if enabled)
        home = cfg.primary_residence_ca
        if home is not None and home.enabled:
            h_val = quantize_cents(home.current_market_value_usd)
            h_mort = quantize_cents(home.mortgage.current_balance_usd)
            h_heloc = (
                quantize_cents(home.heloc.current_balance_usd)
                if (home.heloc is not None and home.heloc.enabled)
                else ZERO
            )
            h_debt = quantize_cents(h_mort + h_heloc)
            h_eq = quantize_cents(max(ZERO, h_val - h_debt))
            h_pmt = quantize_cents(
                home.mortgage.monthly_pi_usd
                + (
                    home.heloc.monthly_payment_usd
                    if (home.heloc is not None and home.heloc.enabled)
                    else ZERO
                )
            )
            total_val = quantize_cents(total_val + h_val)
            total_debt = quantize_cents(total_debt + h_debt)
            total_monthly_pmt = quantize_cents(total_monthly_pmt + h_pmt)
            property_cards.append(
                {
                    "name": "Primary Residence",
                    "type_label": "Primary Residence",
                    "location": f"{cfg.household.state} · USD",
                    "value_usd": h_val,
                    "debt_usd": h_debt,
                    "equity_usd": h_eq,
                    "monthly_payment_usd": h_pmt,
                    "planned_sale_year": scenario.sell_home_year,
                    "note": (
                        f"Mortgage {home.mortgage.interest_rate_annual * Decimal('100'):.3f}%"
                        + (" (ARM)" if home.mortgage.is_arm else "")
                    ),
                }
            )

        # 3. Legacy Foreign Rental Properties
        for fr in cfg.foreign_rental_properties:
            has_any_rentals = True
            has_foreign_rentals = True
            spot = fr.fx_assumptions.spot_usd_per_native
            f_val = quantize_cents(fr.purchase_price_native * spot)
            f_debt = quantize_cents(fr.mortgage.current_balance_native * spot)
            f_eq = quantize_cents(max(ZERO, f_val - f_debt))
            f_pmt = quantize_cents(fr.mortgage.monthly_pi_native * spot)
            total_val = quantize_cents(total_val + f_val)
            total_debt = quantize_cents(total_debt + f_debt)
            total_monthly_pmt = quantize_cents(total_monthly_pmt + f_pmt)
            property_cards.append(
                {
                    "name": fr.name,
                    "type_label": "Foreign Rental",
                    "location": f"{fr.country_code} · {fr.native_currency}",
                    "value_usd": f_val,
                    "debt_usd": f_debt,
                    "equity_usd": f_eq,
                    "monthly_payment_usd": f_pmt,
                    "planned_sale_year": None,
                    "note": (
                        f"Dual ADS ({fr.depreciation_years_federal}y Fed / "
                        f"{fr.depreciation_years_california}y State)"
                    ),
                }
            )

    return templates.TemplateResponse(
        request,
        "real_estate.html",
        {
            "bundle": bundle,
            "scenario": scenario,
            "housing_summary": housing_summary,
            "property_cards": property_cards,
            "has_any_rentals": has_any_rentals,
            "has_foreign_rentals": has_foreign_rentals,
            "state_code": cfg.household.state if cfg is not None else "State",
            "totals": {
                "value_usd": total_val,
                "debt_usd": total_debt,
                "equity_usd": quantize_cents(max(ZERO, total_val - total_debt)),
                "monthly_debt_service_usd": total_monthly_pmt,
            },
        },
    )


@router.get("/mortgage", response_class=HTMLResponse)
def mortgage_view(request: Request) -> Response:
    scenario = _scenario_from_session(request)
    bundle = compute_plan_bundle(scenario)
    housing_summary = (
        compute_monthly_housing_summary(
            bundle.config.primary_residence_ca,
            bundle.config.foreign_rental_properties,
        )
        if bundle.config is not None
        else None
    )
    return templates.TemplateResponse(
        request,
        "mortgage.html",
        {
            "bundle": bundle,
            "scenario": scenario,
            "housing_summary": housing_summary,
        },
    )


@router.get("/foreign-rental", response_class=HTMLResponse)
def foreign_rental_view(request: Request) -> Response:
    scenario = _scenario_from_session(request)
    bundle = compute_plan_bundle(scenario)
    return templates.TemplateResponse(
        request, "foreign_rental.html", {"bundle": bundle, "scenario": scenario}
    )


@router.get("/aca-roth", response_class=HTMLResponse)
def aca_roth_view(request: Request) -> Response:
    return _render_unified_plan_view(request, preset="aca_roth")


def _build_mc_fan_chart(mc: object) -> dict[str, object] | None:
    """Build CSP-safe SVG coordinates (viewBox 0 0 720 220) for Monte Carlo real portfolio fan."""
    yearly = getattr(mc, "yearly_percentiles", None)
    if not yearly or len(yearly) < 2:
        return None
    w_left, w_right, h_top, h_bottom = 64.0, 704.0, 14.0, 192.0
    max_val = max(float(yp.p90_real_usd) for yp in yearly)
    if max_val <= 0:
        max_val = 1.0
    n = len(yearly)

    def _xy(idx: int, val: Decimal) -> tuple[float, float]:
        x = w_left + (w_right - w_left) * (idx / (n - 1))
        y = h_bottom - (h_bottom - h_top) * min(1.0, max(0.0, float(val) / max_val))
        return round(x, 1), round(y, 1)

    p10_pts = [_xy(i, yp.p10_real_usd) for i, yp in enumerate(yearly)]
    p25_pts = [_xy(i, yp.p25_real_usd) for i, yp in enumerate(yearly)]
    p50_pts = [_xy(i, yp.p50_real_usd) for i, yp in enumerate(yearly)]
    p75_pts = [_xy(i, yp.p75_real_usd) for i, yp in enumerate(yearly)]
    p90_pts = [_xy(i, yp.p90_real_usd) for i, yp in enumerate(yearly)]

    def _fmt(pts: list[tuple[float, float]]) -> str:
        return " ".join(f"{x},{y}" for x, y in pts)

    y_ticks = []
    for frac in (0.0, 0.5, 1.0):
        yv = max_val * frac
        yy = round(h_bottom - (h_bottom - h_top) * frac, 1)
        lbl = f"${yv / 1_000_000:.1f}M" if yv >= 1_000_000 else f"${yv / 1_000:.0f}k"
        y_ticks.append({"y": yy, "label": lbl})

    return {
        "outer_band": _fmt(p90_pts + list(reversed(p10_pts))),
        "inner_band": _fmt(p75_pts + list(reversed(p25_pts))),
        "p50_line": _fmt(p50_pts),
        "p10_line": _fmt(p10_pts),
        "p90_line": _fmt(p90_pts),
        "y_ticks": y_ticks,
        "start_year": yearly[0].year,
        "mid_year": yearly[n // 2].year,
        "end_year": yearly[-1].year,
    }


@router.get("/simulations", response_class=HTMLResponse)
def simulations_view(request: Request, rerun: str = "") -> Response:
    scenario = _scenario_from_session(request)
    bundle = compute_plan_bundle(scenario, force_recompute=(rerun == "1"))
    mc_chart = _build_mc_fan_chart(bundle.monte_carlo) if bundle.monte_carlo is not None else None
    has_foreign_rental = bool(
        bundle.config
        and (
            bool(bundle.config.foreign_rental_properties)
            or any(
                p.property_type == PropertyType.FOREIGN_RENTAL
                for p in bundle.config.properties
            )
        )
    )
    return templates.TemplateResponse(
        request,
        "simulations.html",
        {
            "bundle": bundle,
            "scenario": scenario,
            "mc_chart": mc_chart,
            "has_foreign_rental": has_foreign_rental,
        },
    )


def _render_markdown_safe(md_text: str) -> str:
    """Minimal CSP-safe markdown-to-HTML renderer for in-app /methodology documentation."""
    out: list[str] = []
    in_list = False
    for raw_line in md_text.splitlines():
        line = raw_line.rstrip()
        if not line.strip():
            if in_list:
                out.append("</ul>")
                in_list = False
            continue
        if line.strip() == "---":
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append("<hr>")
            continue
        escaped = html.escape(line)
        escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
        escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
        if escaped.startswith("### "):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<h3>{escaped[4:]}</h3>")
        elif escaped.startswith("## "):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<h2>{escaped[3:]}</h2>")
        elif escaped.startswith("# "):
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<h1>{escaped[2:]}</h1>")
        elif escaped.lstrip().startswith("- "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{escaped.lstrip()[2:]}</li>")
        else:
            if in_list:
                out.append("</ul>")
                in_list = False
            out.append(f"<p>{escaped}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


@router.get("/methodology", response_class=HTMLResponse)
def methodology_view(request: Request) -> Response:
    doc_path = Path(__file__).resolve().parent.parent / "data" / "tax-methodology.md"
    raw = (
        doc_path.read_text(encoding="utf-8")
        if doc_path.is_file()
        else "# Tax & Planning Methodology\n\nDocumentation file not found."
    )
    return templates.TemplateResponse(
        request,
        "methodology.html",
        {"body_html": _render_markdown_safe(raw)},
    )


@router.get("/export/workbook.xlsx")
def download_workbook_xlsx(request: Request) -> Response:
    scenario = _scenario_from_session(request)
    bundle = compute_plan_bundle(scenario)
    if bundle.deterministic is None:
        raise HTTPException(status_code=503, detail=bundle.error or "Plan unavailable")
    payload = export_workbook_bytes(
        bundle.deterministic,
        shiller=bundle.shiller,
        monte_carlo=bundle.monte_carlo,
        mortgage_comparison=bundle.mortgage_comparison,
    )
    return download_response(payload, "centsibility_workbook.xlsx", media_type=MEDIA_TYPE_XLSX)


@router.get("/export/ledger.csv")
def download_ledger_csv(request: Request) -> Response:
    scenario = _scenario_from_session(request)
    bundle = compute_plan_bundle(scenario)
    if bundle.deterministic is None:
        raise HTTPException(status_code=503, detail=bundle.error or "Plan unavailable")
    payload = export_ledger_csv_bytes(bundle.deterministic)
    return download_response(payload, "centsibility_ledger.csv", media_type=MEDIA_TYPE_CSV)
