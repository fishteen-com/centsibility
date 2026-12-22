"""Generate 100% synthetic financial fixtures for local development and automated tests.

Writes ONLY fake data into a gitignored directory (default: `./dev_data` or pytest `tmp_path`):
- `config.yaml`: validated MFJ household configuration
- `brokerage-lots/`: realistic Fidelity, Vanguard, and Schwab tax-lot CSVs
- `actual_seed.json`: 36 months of synthetic USD Actual Budget accounts, categories & transactions
- `secrets/` (when `--with-docker-secrets` is set): synthetic dev-only Docker secrets
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import secrets
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from centsibility.config import load_config
from centsibility.money import CENT, decimal_to_cents, quantize_cents

DEV_SYNTHETIC_UI_PASSPHRASE = "dev-only-synthetic-passphrase"
DEV_SYNTHETIC_ACTUAL_PASSWORD = "dev-actual-synthetic-password"
DEV_SYNTHETIC_E2EE_PASSWORD = "dev-e2ee-synthetic-key"


@dataclass(frozen=True)
class FixtureManifest:
    output_dir: Path
    config_path: Path
    brokerage_dir: Path
    actual_seed_path: Path
    secrets_dir: Path | None
    expected_trailing_spend_usd: dict[int, dict[str, str]]


def _write_mode_600(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)


def _build_synthetic_config_dict() -> dict[str, Any]:
    example_path = Path(__file__).resolve().parent.parent / "config.example.yaml"
    data = yaml.safe_load(example_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise RuntimeError("config.example.yaml did not parse as a mapping")
    return data


def _write_fidelity_csv(path: Path) -> None:
    rows = [
        {
            "Symbol": "VTI",
            "Description": "VANGUARD TOTAL STOCK MARKET ETF",
            "Acquired": "Mar-15-2019",
            "Quantity": "420.000",
            "Cost Basis Total": "$60,480.00",
            "Average Cost Basis": "$144.00",
            "Current Value": "$121,800.00",
            "Term": "Long-term",
        },
        {
            "Symbol": "VTI",
            "Description": "VANGUARD TOTAL STOCK MARKET ETF",
            "Acquired": "Feb-29-2024",
            "Quantity": "150.000",
            "Cost Basis Total": "$37,500.00",
            "Average Cost Basis": "$250.00",
            "Current Value": "$43,500.00",
            "Term": "Long-term",
        },
        {
            "Symbol": "VXUS",
            "Description": "VANGUARD TOTAL INTL STOCK ETF",
            "Acquired": "Jun-10-2025",
            "Quantity": "800.000",
            "Cost Basis Total": "$50,400.00",
            "Average Cost Basis": "$63.00",
            "Current Value": "$49,600.00",
            "Term": "Long-term",
        },
        {
            "Symbol": "VTI",
            "Description": "VANGUARD TOTAL STOCK MARKET ETF",
            "Acquired": "Aug-20-2026",
            "Quantity": "65.500",
            "Cost Basis Total": "$18,995.00",
            "Average Cost Basis": "$290.00",
            "Current Value": "$18,995.00",
            "Term": "Short-term",
        },
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _write_vanguard_csv(path: Path) -> None:
    rows = [
        {
            "Account Number": "SYN-VG-0001",
            "Investment Name": "Vanguard Total Stock Market Index ETF",
            "Symbol": "VTI",
            "Acquired Date": "04/12/2018",
            "Quantity": "310.0000",
            "Cost Basis Method": "SpecID",
            "Total Cost": "42470.00",
            "Current Value": "89900.00",
            "Short/Long": "Long",
        },
        {
            "Account Number": "SYN-VG-0001",
            "Investment Name": "Vanguard Total Bond Market ETF",
            "Symbol": "BND",
            "Acquired Date": "11/05/2021",
            "Quantity": "700.0000",
            "Cost Basis Method": "SpecID",
            "Total Cost": "59500.00",
            "Current Value": "51800.00",
            "Short/Long": "Long",
        },
        {
            "Account Number": "SYN-VG-0001",
            "Investment Name": "Vanguard Total Intl Stock ETF",
            "Symbol": "VXUS",
            "Acquired Date": "01/18/2024",
            "Quantity": "550.0000",
            "Cost Basis Method": "SpecID",
            "Total Cost": "31900.00",
            "Current Value": "34100.00",
            "Short/Long": "Long",
        },
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _write_schwab_csv(path: Path) -> None:
    rows = [
        {
            "Symbol": "SCHB",
            "Open Date": "07/22/2020",
            "Quantity": "950.0000",
            "Cost/Share": "$38.20",
            "Cost Basis": "$36,290.00",
            "Market Value": "$62,700.00",
            "Gain/Loss ($)": "+$26,410.00",
            "Holding Period": "Long Term",
        },
        {
            "Symbol": "SGOV",
            "Open Date": "03/01/2026",
            "Quantity": "600.0000",
            "Cost/Share": "$100.25",
            "Cost Basis": "$60,150.00",
            "Market Value": "$60,300.00",
            "Gain/Loss ($)": "+$150.00",
            "Holding Period": "Short Term",
        },
        {
            "Symbol": "SCHZ",
            "Open Date": "09/14/2022",
            "Quantity": "500.0000",
            "Cost/Share": "$47.80",
            "Cost Basis": "$23,900.00",
            "Market Value": "$22,850.00",
            "Gain/Loss ($)": "-$1,050.00",
            "Holding Period": "Long Term",
        },
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def _build_actual_seed(
    seed: int, *, as_of: date
) -> tuple[dict[str, Any], dict[int, dict[str, str]]]:
    rng = random.Random(seed)

    accounts = [
        {"name": "Checking Joint", "offbudget": False, "starting_balance_cents": 1_850_000},
        {"name": "US Treasury Buffer", "offbudget": True, "starting_balance_cents": 22_000_000},
        {"name": "Taxable Fidelity", "offbudget": True, "starting_balance_cents": 23_389_500},
        {"name": "Taxable Vanguard", "offbudget": True, "starting_balance_cents": 17_580_000},
        {"name": "Taxable Schwab", "offbudget": True, "starting_balance_cents": 14_585_000},
        {"name": "401k Primary", "offbudget": True, "starting_balance_cents": 82_000_000},
        {"name": "Trad IRA Spouse", "offbudget": True, "starting_balance_cents": 41_000_000},
        {"name": "Roth IRA Primary", "offbudget": True, "starting_balance_cents": 26_500_000},
        {"name": "HSA Primary", "offbudget": True, "starting_balance_cents": 6_400_000},
    ]

    category_groups = [
        {
            "name": "Housing",
            "categories": ["Mortgage P&I", "Property Tax", "Home Insurance & Maint"],
        },
        {"name": "Living Essentials", "categories": ["Groceries", "Utilities", "Auto & Transit"]},
        {"name": "Healthcare", "categories": ["Medical & Dental"]},
        {"name": "Travel & Dining", "categories": ["Dining Out", "Travel"]},
        {"name": "Work & Family", "categories": ["Work Commute", "Childcare / Tuition"]},
    ]

    monthly_templates: list[tuple[str, str, Decimal, Decimal]] = [
        ("Housing", "Mortgage P&I", Decimal("3769.70"), Decimal("0.00")),
        ("Housing", "Property Tax", Decimal("1212.26"), Decimal("0.00")),
        ("Housing", "Home Insurance & Maint", Decimal("1091.67"), Decimal("120.00")),
        ("Living Essentials", "Groceries", Decimal("1150.00"), Decimal("85.00")),
        ("Living Essentials", "Utilities", Decimal("380.00"), Decimal("45.00")),
        ("Living Essentials", "Auto & Transit", Decimal("410.00"), Decimal("40.00")),
        ("Healthcare", "Medical & Dental", Decimal("320.00"), Decimal("60.00")),
        ("Travel & Dining", "Dining Out", Decimal("650.00"), Decimal("90.00")),
        ("Travel & Dining", "Travel", Decimal("850.00"), Decimal("200.00")),
        ("Work & Family", "Work Commute", Decimal("290.00"), Decimal("25.00")),
        ("Work & Family", "Childcare / Tuition", Decimal("1400.00"), Decimal("0.00")),
    ]

    # Build exactly 36 full calendar months ending with the month prior to `as_of`
    months: list[tuple[int, int]] = []
    year, month = as_of.year, as_of.month
    for _ in range(36):
        month -= 1
        if month == 0:
            month = 12
            year -= 1
        months.append((year, month))
    months.reverse()

    transactions: list[dict[str, Any]] = []
    monthly_totals: list[dict[str, Decimal]] = []

    for y, m in months:
        month_spend: dict[str, Decimal] = {}
        tx_date = date(y, m, 15).isoformat()
        for group, category, base, jitter in monthly_templates:
            if jitter > Decimal("0"):
                delta_cents = rng.randint(-decimal_to_cents(jitter), decimal_to_cents(jitter))
                amount = quantize_cents(base + (Decimal(delta_cents) * CENT))
            else:
                amount = quantize_cents(base)
            # Actual Budget records outflows as negative integer cents
            transactions.append(
                {
                    "date": tx_date,
                    "account": "Checking Joint",
                    "payee": f"Synthetic {category}",
                    "group": group,
                    "category": category,
                    "amount_cents": -decimal_to_cents(amount),
                    "notes": "synthetic-fixture",
                }
            )
            month_spend[category] = amount
        monthly_totals.append(month_spend)

    expected_trailing: dict[int, dict[str, str]] = {}
    for window in (12, 24, 36):
        slice_months = monthly_totals[-window:]
        totals: dict[str, Decimal] = {}
        for m_spend in slice_months:
            for cat, amt in m_spend.items():
                totals[cat] = totals.get(cat, Decimal("0.00")) + amt
        # Annualized spend = (sum over window) * (12 / window)
        factor = Decimal(12) / Decimal(window)
        expected_trailing[window] = {
            cat: str(quantize_cents(total * factor)) for cat, total in sorted(totals.items())
        }

    seed_payload = {
        "budget_name": "US Household (USD)",
        "currency": "USD",
        "as_of": as_of.isoformat(),
        "months_count": len(months),
        "accounts": accounts,
        "category_groups": category_groups,
        "transactions": transactions,
        "expected_annualized_trailing_usd": {str(k): v for k, v in expected_trailing.items()},
    }
    return seed_payload, expected_trailing


def generate_all_fixtures(
    output_dir: Path,
    *,
    seed: int = 2026,
    as_of: date = date(2026, 11, 1),
    with_docker_secrets: bool = False,
) -> FixtureManifest:
    """Create a complete synthetic data directory suitable for local dev, tests, or Docker E2E."""
    output_dir.mkdir(parents=True, exist_ok=True)
    brokerage_dir = output_dir / "brokerage-lots"
    brokerage_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "actual-data").mkdir(parents=True, exist_ok=True)

    config_data = _build_synthetic_config_dict()
    config_path = output_dir / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(config_data, sort_keys=False),
        encoding="utf-8",
    )
    # Validate immediately against strict Pydantic schema
    load_config(config_path)

    _write_fidelity_csv(brokerage_dir / "fidelity_lots_2026Q3.csv")
    _write_vanguard_csv(brokerage_dir / "vanguard_lots_2026Q3.csv")
    _write_schwab_csv(brokerage_dir / "schwab_lots_2026Q3.csv")

    seed_payload, expected_trailing = _build_actual_seed(seed, as_of=as_of)
    actual_seed_path = output_dir / "actual_seed.json"
    actual_seed_path.write_text(json.dumps(seed_payload, indent=2), encoding="utf-8")

    secrets_dir: Path | None = None
    if with_docker_secrets:
        from argon2 import PasswordHasher

        secrets_dir = output_dir / "secrets"
        secrets_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(secrets_dir, 0o700)

        hasher = PasswordHasher()
        _write_mode_600(secrets_dir / "actual_password.txt", DEV_SYNTHETIC_ACTUAL_PASSWORD + "\n")
        _write_mode_600(secrets_dir / "actual_e2ee_us.txt", DEV_SYNTHETIC_E2EE_PASSWORD + "\n")
        _write_mode_600(
            secrets_dir / "ui_passphrase_hash.txt",
            hasher.hash(DEV_SYNTHETIC_UI_PASSPHRASE) + "\n",
        )
        _write_mode_600(secrets_dir / "session_secret.txt", secrets.token_hex(32) + "\n")

    return FixtureManifest(
        output_dir=output_dir,
        config_path=config_path,
        brokerage_dir=brokerage_dir,
        actual_seed_path=actual_seed_path,
        secrets_dir=secrets_dir,
        expected_trailing_spend_usd=expected_trailing,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate synthetic fixtures for centsibility.")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("dev_data"),
        help="Target gitignored directory (default: ./dev_data)",
    )
    parser.add_argument("--seed", type=int, default=2026, help="PRNG seed for reproducibility")
    parser.add_argument(
        "--with-docker-secrets",
        action="store_true",
        help="Also generate synthetic dev-only Docker secrets in <output>/secrets/",
    )
    args = parser.parse_args()
    manifest = generate_all_fixtures(
        args.output,
        seed=args.seed,
        with_docker_secrets=args.with_docker_secrets,
    )
    print(f"Generated synthetic fixtures in {manifest.output_dir.resolve()}")
    print(f"  config:      {manifest.config_path}")
    print(f"  brokerage:   {manifest.brokerage_dir}")
    print(f"  actual seed: {manifest.actual_seed_path}")
    if manifest.secrets_dir:
        print(f"  secrets:     {manifest.secrets_dir} (dev-only synthetic credentials)")


if __name__ == "__main__":
    main()
