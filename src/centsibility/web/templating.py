"""Jinja2 template environment, exact-Decimal formatting filters, and CSRF template global."""

from __future__ import annotations

import hashlib
from decimal import Decimal
from functools import lru_cache
from pathlib import Path

from fastapi import Request
from fastapi.templating import Jinja2Templates

from centsibility.money import HUNDRED, quantize_cents
from centsibility.security.auth import demo_readonly_enabled
from centsibility.security.csrf import get_or_create_csrf_token
from centsibility.storage.db import CentsibilityStore
from centsibility.storage.models import SetupProgress
from centsibility.web.forms import resolve_flashes

WEB_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


@lru_cache(maxsize=16)
def asset_url(filename: str) -> str:
    """Return a cache-busted local `/static/<filename>?v=<sha256[:10]>` URL."""
    path = STATIC_DIR / filename
    if path.is_file():
        digest = hashlib.sha256(path.read_bytes()).hexdigest()[:10]
        return f"/static/{filename}?v={digest}"
    return f"/static/{filename}"


def fmt_money(value: Decimal | None, signed: bool = False) -> str:
    if value is None:
        return "—"
    amount = quantize_cents(value)
    sign = "-" if amount < 0 else ("+" if signed and amount > 0 else "")
    return f"{sign}${abs(amount):,.2f}"


def fmt_pct_ratio(value: Decimal | None, signed: bool = False) -> str:
    """Format a decimal fraction (e.g., 0.085 -> '8.50%')."""
    if value is None:
        return "—"
    pct = quantize_cents(value * HUNDRED)
    sign = "-" if pct < 0 else ("+" if signed and pct > 0 else "")
    return f"{sign}{abs(pct):,.2f}%"


def fmt_pct_input(value: Decimal | None) -> str:
    """Format a decimal fraction for HTML percentage inputs (e.g., 0.03125 -> '3.125')."""
    if value is None:
        return ""
    scaled = (value * HUNDRED).normalize()
    text = format(scaled, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


_HUMAN_LABELS: dict[str, str] = {
    # Tax buckets
    "cash_treasury": "Cash / Treasury",
    "taxable_brokerage": "Taxable Brokerage",
    "traditional_ira": "Traditional IRA",
    "traditional_401k": "Traditional 401(k)",
    "traditional_403b": "Traditional 403(b)",
    "roth_ira": "Roth IRA",
    "roth_401k": "Roth 401(k)",
    "hsa": "HSA",
    # ACA CSR tiers & regimes
    "csr_94": "Silver 94 (CSR)",
    "csr_87": "Silver 87 (CSR)",
    "csr_73": "Silver 73 (CSR)",
    "silver_standard": "Silver Standard",
    "medicare_only": "Medicare (65+)",
    "aca_magi_capped": "ACA Capped",
    "uncapped": "Uncapped",
    # Lot strategies
    "tax_aca_optimized": "Tax & ACA Optimized",
    "high_basis_first": "High-Basis First",
    "tax_loss_then_high_basis": "Tax-Loss → High-Basis",
    "gain_neutral": "Gain-Neutral",
    "zero_loss_high_basis": "Zero-Loss / High-Basis",
    "tax_gain_harvest": "Tax-Gain Harvest",
    "concentrated_derisk": "De-Risk Concentrated Stock",
    "fifo": "FIFO",
    # Filing status
    "mfj": "Married Filing Jointly",
    "single": "Single",
    "hoh": "Head of Household",
    "mfs": "Married Filing Separately",
    # Spending behavior & inflation curves
    "essential_ongoing": "Essential (Ongoing)",
    "discretionary_ongoing": "Discretionary (Ongoing)",
    "ends_at_retirement": "Ends at Retirement",
    "ends_on_date": "Ends on Date",
    "managed_by_real_estate": "Managed by Real Estate",
    "cpi": "CPI",
    "cpi_plus": "CPI + Spread",
    "healthcare_cpi": "Healthcare CPI",
    "fixed": "Fixed (0% Inflation)",
    # SEPP methods
    "rmd": "RMD Method",
    "fixed_amortization": "Fixed Amortization",
    "fixed_annuitization": "Fixed Annuitization",
    # Asset classes
    "us_equity": "US Equity",
    "intl_equity": "Intl Equity",
    "bonds": "Bonds",
    # Spending Analyzer bank/card formats & account kinds
    "sfcu": "SFCU Checking/Savings",
    "chase": "Chase Checking/Savings",
    "chase_card": "Chase Credit Card",
    "capital_one": "Capital One Credit Card",
    "discover": "Discover Credit Card",
    "citi": "Citi Credit Card",
    "custom": "Generic CSV",
    "bank": "Bank Account",
    "credit_card": "Credit Card",
    "contains": "Contains",
    "starts_with": "Starts With",
    "regex": "Regex",
    "manual": "Manual Amount",
    "linked_expense_type": "Linked Category",
    "category": "Category Bucket",
    # Generic real estate & loans (OSS v2)
    "primary_residence": "Primary Residence",
    "second_home": "Second / Vacation Home",
    "us_rental": "US Domestic Rental",
    "foreign_rental": "Foreign Rental",
    "land": "Land",
    "mortgage_fixed": "Fixed Mortgage",
    "mortgage_arm": "Adjustable-Rate Mortgage (ARM)",
    "heloc": "HELOC",
    "second_mortgage": "2nd Mortgage",
    "other": "Other Loan",
    # Income streams (OSS v2)
    "w2_salary": "W-2 Salary / Bonus",
    "self_employment": "1099 / Self-Employment",
    "pension": "Pension",
    "annuity": "Annuity",
    "one_time": "One-Time Windfall / RSU",
    "other_passive": "Other Passive Income",
    "ordinary": "Ordinary Income",
    "ltcg": "Long-Term Capital Gain",
    "tax_free": "Tax-Free",
}


_BUCKET_DISPLAY_LABELS: dict[str, str] = {
    "fixed": "Fixed",
    "discretionary": "Flexible",
    "maybe": "Maybe",
    "excluded": "Excluded",
    "unreviewed": "Needs Review",
    "confirmed": "Total Spend",
    "upperbound": "Max Spend (+ Maybe)",
}


def fmt_bucket(value: object) -> str:
    """Format an EligibilityStatus / spend-bucket identifier using consistent UI terminology."""
    if value is None:
        return "—"
    raw = str(getattr(value, "value", value)).strip()
    if not raw:
        return "—"
    return _BUCKET_DISPLAY_LABELS.get(raw.lower(), raw)


def fmt_merchant(tx: object) -> str:
    """Return normalized display merchant for a BankTransaction (falling back to clean name)."""
    from centsibility.domain.expenses.merchants import clean_merchant_name

    dm = str(getattr(tx, "display_merchant", "") or "").strip()
    if dm:
        return dm
    desc = str(getattr(tx, "description", "") or "").strip()
    return clean_merchant_name(desc) or desc


def fmt_tags_list(raw: object) -> tuple[str, ...]:
    """Parse a transaction's comma-separated tags into normalized tag slugs."""
    from centsibility.domain.expenses.merchants import normalize_tags

    return normalize_tags(str(raw or ""))


def fmt_label(value: object) -> str:
    """Convert raw enum / snake_case identifiers into plain-English UI labels."""
    if value is None:
        return "—"
    raw = str(getattr(value, "value", value)).strip()
    if not raw:
        return "—"
    return _HUMAN_LABELS.get(raw.lower(), raw.replace("_", " ").title())


def fmt_plural(count: int, singular: str, plural: str | None = None) -> str:
    """Format count + correctly pluralized noun (e.g., '1 lot' vs '2 lots')."""
    noun = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {noun}"


def get_nav_setup_progress() -> SetupProgress | None:
    """Safely fetch setup progress for sidebar auto-open & Day 0 stepper."""
    try:
        return CentsibilityStore().get_setup_progress()
    except Exception:
        return None


def is_demo_mode() -> bool:
    """Return True when the database currently holds synthetic sample household data."""
    try:
        return CentsibilityStore().is_demo_mode()
    except Exception:
        return False


def get_active_scenario_labels(request: Request) -> tuple[str, ...]:
    """Return human-readable labels for any active session What-If scenario overrides."""
    raw = request.session.get("scenario", {})
    if not isinstance(raw, dict):
        return ()
    labels: list[str] = []
    if raw.get("enhanced_8_5_cap"):
        labels.append("Enhanced 8.5% ACA Cap")
    if isinstance(raw.get("primary_payoff_year"), int):
        labels.append(f"Early Mortgage Payoff {raw['primary_payoff_year']}")
    if isinstance(raw.get("sell_home_year"), int):
        labels.append(f"Sell Primary Home {raw['sell_home_year']}")
    if raw.get("fx_volatility") is False:
        labels.append("Deterministic FX")
    buf = raw.get("cash_buffer_months")
    if isinstance(buf, int) and buf > 0:
        labels.append(f"{buf}-Mo Cash Buffer Floor")
    return tuple(labels)


templates.env.filters.update(
    money=fmt_money,
    pct=fmt_pct_ratio,
    pct_input=fmt_pct_input,
    label=fmt_label,
    bucket=fmt_bucket,
    merchant=fmt_merchant,
    tags_list=fmt_tags_list,
)
templates.env.globals.update(
    csrf_token=get_or_create_csrf_token,
    asset_url=asset_url,
    plural=fmt_plural,
    resolve_flashes=resolve_flashes,
    get_nav_setup_progress=get_nav_setup_progress,
    is_demo_mode=is_demo_mode,
    is_demo_readonly=demo_readonly_enabled,
    get_active_scenario_labels=get_active_scenario_labels,
)
