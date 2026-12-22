"""1-click multi-sheet Excel (.xlsx) and CSV audit ledger exporter.

Sheets in `.xlsx`:
1. Summary
2. Annual Audit Ledger
3. Fed vs CA Tax
4. Foreign Rental & Sec 988
5. Roth Ladder
6. ACA & IRMAA
7. Backtest & MC
"""

from __future__ import annotations

import csv
import io
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from openpyxl import Workbook

from centsibility.export._excel_style import (
    CURRENCY_FMT,
    PCT_FMT,
    ColumnSpec,
    populate_sheet_from_specs,
    style_table_sheet,
)
from centsibility.simulation.deterministic import (
    DeterministicResult,
    LedgerYearRow,
    MortgagePayoffComparison,
)
from centsibility.simulation.monte_carlo import MonteCarloResult
from centsibility.simulation.shiller_backtest import ShillerBacktestResult

_LEDGER_COLUMNS: tuple[ColumnSpec[LedgerYearRow], ...] = (
    ColumnSpec("Year", lambda r: r.year),
    ColumnSpec("Ages", lambda r: "/".join(str(a) for a in r.member_ages)),
    ColumnSpec("Retired", lambda r: "Yes" if r.is_retired else "No"),
    ColumnSpec("Essential_Non_Housing_USD", lambda r: r.essential_non_housing_usd, "currency"),
    ColumnSpec(
        "Discretionary_Non_Housing_USD", lambda r: r.discretionary_non_housing_usd, "currency"
    ),
    ColumnSpec("Primary_Housing_Outflow_USD", lambda r: r.primary_housing_outflow_usd, "currency"),
    ColumnSpec("Total_Spending_USD", lambda r: r.total_spending_usd, "currency"),
    ColumnSpec("Fixed_Inflows_USD", lambda r: r.solve_result.fixed_cash_inflows_usd, "currency"),
    ColumnSpec(
        "Withdraw_Cash_USD",
        lambda r: r.solve_result.withdrawal_cash_treasury_usd,
        "currency",
    ),
    ColumnSpec(
        "Withdraw_Taxable_Gross_USD",
        lambda r: r.solve_result.withdrawal_taxable_gross_usd,
        "currency",
    ),
    ColumnSpec(
        "Withdraw_Traditional_Mandatory_USD",
        lambda r: r.solve_result.withdrawal_traditional_mandatory_usd,
        "currency",
    ),
    ColumnSpec(
        "Withdraw_Traditional_Free_USD",
        lambda r: r.solve_result.withdrawal_traditional_penalty_free_usd,
        "currency",
    ),
    ColumnSpec(
        "Withdraw_Traditional_Penalized_USD",
        lambda r: r.solve_result.withdrawal_traditional_penalized_usd,
        "currency",
    ),
    ColumnSpec("Withdraw_Roth_USD", lambda r: r.solve_result.withdrawal_roth_usd, "currency"),
    ColumnSpec("Withdraw_HSA_USD", lambda r: r.solve_result.withdrawal_hsa_usd, "currency"),
    ColumnSpec("Roth_Conversion_USD", lambda r: r.solve_result.roth_conversion_usd, "currency"),
    ColumnSpec(
        "Federal_Tax_USD",
        lambda r: r.solve_result.tax_result.federal_total_tax,
        "currency",
    ),
    ColumnSpec("CA_Tax_USD", lambda r: r.solve_result.tax_result.ca_total_tax, "currency"),
    ColumnSpec(
        "Medicare_and_IRMAA_USD",
        lambda r: r.solve_result.tax_result.irmaa.total_medicare_part_b_and_irmaa_annual_usd,
        "currency",
    ),
    ColumnSpec(
        "ACA_Net_Premium_USD",
        lambda r: r.solve_result.aca_result.net_premium_annual_usd,
        "currency",
    ),
    ColumnSpec(
        "Reinvested_Surplus_USD", lambda r: r.solve_result.reinvested_surplus_usd, "currency"
    ),
    ColumnSpec("Shortfall_USD", lambda r: r.solve_result.shortfall_usd, "currency"),
    ColumnSpec(
        "Cash_Flow_Residual_USD", lambda r: r.solve_result.cash_flow_residual_usd, "currency"
    ),
    ColumnSpec("Ending_Portfolio_USD", lambda r: r.ending_portfolio_usd, "currency"),
    ColumnSpec("Ending_Home_Equity_USD", lambda r: r.ending_home_equity_usd, "currency"),
    ColumnSpec("Ending_Net_Worth_USD", lambda r: r.ending_net_worth_usd, "currency"),
)

LEDGER_CSV_HEADERS: tuple[str, ...] = tuple(c.header for c in _LEDGER_COLUMNS)

_TAX_COLUMNS: tuple[ColumnSpec[LedgerYearRow], ...] = (
    ColumnSpec("Year", lambda r: r.year),
    ColumnSpec("Federal AGI", lambda r: r.solve_result.tax_result.federal_agi, "currency"),
    ColumnSpec("ACA MAGI", lambda r: r.solve_result.tax_result.aca_magi, "currency"),
    ColumnSpec(
        "Taxable SS (Fed)",
        lambda r: r.solve_result.tax_result.taxable_social_security_fed,
        "currency",
    ),
    ColumnSpec(
        "Taxable SS (CA)",
        lambda r: r.solve_result.tax_result.taxable_social_security_ca,
        "currency",
    ),
    ColumnSpec(
        "CA Treasury Exempt",
        lambda r: r.solve_result.tax_result.ca_treasury_exempt_interest,
        "currency",
    ),
    ColumnSpec("CA HSA Tax Drag", lambda r: r.solve_result.tax_result.ca_hsa_tax_drag, "currency"),
    ColumnSpec(
        "Fed Ordinary Tax", lambda r: r.solve_result.tax_result.federal_ordinary_tax, "currency"
    ),
    ColumnSpec("Fed LTCG Tax", lambda r: r.solve_result.tax_result.federal_ltcg_tax, "currency"),
    ColumnSpec("Fed NIIT", lambda r: r.solve_result.tax_result.federal_niit, "currency"),
    ColumnSpec(
        "Fed Form 1116 FTC", lambda r: r.solve_result.tax_result.federal_ftc_allowed, "currency"
    ),
    ColumnSpec(
        "Fed FTC Carryforward",
        lambda r: r.solve_result.tax_result.federal_ftc_new_carryforward,
        "currency",
    ),
    ColumnSpec(
        "Fed Early Penalty", lambda r: r.solve_result.tax_result.federal_early_penalty, "currency"
    ),
    ColumnSpec("Fed Total Tax", lambda r: r.solve_result.tax_result.federal_total_tax, "currency"),
    ColumnSpec("CA Regular Tax", lambda r: r.solve_result.tax_result.ca_regular_tax, "currency"),
    ColumnSpec("CA 1% MHSA", lambda r: r.solve_result.tax_result.ca_mhsa_tax, "currency"),
    ColumnSpec(
        "CA Early Penalty",
        lambda r: r.solve_result.tax_result.ca_early_penalty,
        "currency",
    ),
    ColumnSpec("CA Total Tax", lambda r: r.solve_result.tax_result.ca_total_tax, "currency"),
    ColumnSpec(
        "Fed Marginal Rate",
        lambda r: r.solve_result.tax_result.federal_marginal_ordinary_rate,
        "pct",
    ),
    ColumnSpec("CA Marginal Rate", lambda r: r.solve_result.tax_result.ca_marginal_rate, "pct"),
)

_FOREIGN_RENTAL_COLUMNS: tuple[ColumnSpec[LedgerYearRow], ...] = (
    ColumnSpec("Year", lambda r: r.year),
    ColumnSpec("Net Cash Flow (USD)", lambda r: r.foreign_rental_net_cf_usd, "currency"),
    ColumnSpec("Schedule E Fed (USD)", lambda r: r.foreign_rental_sched_e_fed_usd, "currency"),
    ColumnSpec("Schedule E CA (USD)", lambda r: r.foreign_rental_sched_e_ca_usd, "currency"),
    ColumnSpec("Suspended PAL Fed (USD)", lambda r: r.foreign_rental_pal_fed_usd, "currency"),
    ColumnSpec("Suspended PAL CA (USD)", lambda r: r.foreign_rental_pal_ca_usd, "currency"),
    ColumnSpec("IRC Sec 988 FX Gain/Loss (USD)", lambda r: r.sec988_fx_gain_loss_usd, "currency"),
    ColumnSpec("Sec 988 Warnings", lambda r: " | ".join(r.sec988_warnings)),
)

_ROTH_LADDER_COLUMNS: tuple[ColumnSpec[LedgerYearRow], ...] = (
    ColumnSpec("Year", lambda r: r.year),
    ColumnSpec(
        "Conversion Executed (USD)",
        lambda r: r.solve_result.roth_conversion_usd,
        "currency",
    ),
    ColumnSpec("Roth Withdrawn (USD)", lambda r: r.solve_result.withdrawal_roth_usd, "currency"),
    ColumnSpec(
        "Ending Contributions Basis (USD)",
        lambda r: r.solve_result.ending_portfolio.roth_state.original_contributions,
        "currency",
    ),
    ColumnSpec(
        "Ending Roth Balance (USD)",
        lambda r: r.solve_result.ending_portfolio.roth_state.total_balance,
        "currency",
    ),
    ColumnSpec(
        "Active Conversion Cohorts (TaxYear:UnlockYear:Amount)",
        lambda r: ", ".join(
            f"{c.tax_year}->{c.tax_year + 5}:${c.total_remaining:,.2f}"
            for c in r.solve_result.ending_portfolio.roth_state.cohorts
        ),
    ),
)

_ACA_IRMAA_COLUMNS: tuple[ColumnSpec[LedgerYearRow], ...] = (
    ColumnSpec("Year", lambda r: r.year),
    ColumnSpec("Pre-65 Covered", lambda r: r.solve_result.aca_result.pre_65_covered_count),
    ColumnSpec("ACA MAGI (USD)", lambda r: r.solve_result.tax_result.aca_magi, "currency"),
    ColumnSpec("FPL (USD)", lambda r: r.solve_result.aca_result.fpl_usd, "currency"),
    ColumnSpec(
        "FPL Ratio",
        lambda r: r.solve_result.aca_result.fpl_ratio.quantize(
            Decimal("0.0001"), rounding=ROUND_HALF_UP
        ),
        "pct",
    ),
    ColumnSpec(
        "Silver SLCSP (USD)",
        lambda r: r.solve_result.aca_result.benchmark_slcsp_annual_usd,
        "currency",
    ),
    ColumnSpec(
        "PTC Subsidy (USD)",
        lambda r: r.solve_result.aca_result.premium_tax_credit_annual_usd,
        "currency",
    ),
    ColumnSpec(
        "Net ACA Premium (USD)",
        lambda r: r.solve_result.aca_result.net_premium_annual_usd,
        "currency",
    ),
    ColumnSpec(
        "Hit 400% Cliff",
        lambda r: "YES" if r.solve_result.aca_result.hit_400_fpl_cliff else "No",
    ),
    ColumnSpec("CSR Tier", lambda r: r.solve_result.aca_result.csr_tier.value),
    ColumnSpec(
        "Est OOP (USD)", lambda r: r.solve_result.aca_result.estimated_oop_annual_usd, "currency"
    ),
    ColumnSpec("IRMAA Tier", lambda r: r.solve_result.tax_result.irmaa.tier_index),
    ColumnSpec(
        "IRMAA Surcharge (USD)",
        lambda r: r.solve_result.tax_result.irmaa.total_irmaa_surcharge_annual_usd,
        "currency",
    ),
    ColumnSpec(
        "Medicare Part B + IRMAA (USD)",
        lambda r: r.solve_result.tax_result.irmaa.total_medicare_part_b_and_irmaa_annual_usd,
        "currency",
    ),
)


def export_ledger_csv_bytes(result: DeterministicResult) -> bytes:
    """Serialize the exact-Decimal Annual Audit Ledger to UTF-8 CSV bytes."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(LEDGER_CSV_HEADERS)
    for row in result.rows:
        writer.writerow([str(col.getter(row)) for col in _LEDGER_COLUMNS])
    return buf.getvalue().encode("utf-8")


def export_audit_ledger_csv(result: DeterministicResult, output_path: Path) -> Path:
    """Write the exact-Decimal Annual Audit Ledger CSV to disk."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(export_ledger_csv_bytes(result))
    return output_path


def build_audit_workbook(
    deterministic: DeterministicResult,
    *,
    shiller: ShillerBacktestResult | None = None,
    monte_carlo: MonteCarloResult | None = None,
    mortgage_comparison: MortgagePayoffComparison | None = None,
) -> Workbook:
    """Build the 7-sheet OpenPyXL audit workbook."""
    wb = Workbook()

    # 1. Summary
    ws_sum = wb.active
    assert ws_sum is not None
    ws_sum.title = "Summary"
    ws_sum.append(["Metric", "Value"])
    summary_rows: list[tuple[str, object, str | None]] = []
    if deterministic.rows:
        summary_rows.append(
            ("Horizon", f"{deterministic.rows[0].year}-{deterministic.rows[-1].year}", None)
        )
        summary_rows.append(
            ("Starting Portfolio (USD)", deterministic.rows[0].starting_portfolio_usd, CURRENCY_FMT)
        )
    summary_rows.extend(
        [
            ("Ending Portfolio (USD)", deterministic.ending_portfolio_usd, CURRENCY_FMT),
            ("Ending Net Worth (USD)", deterministic.ending_net_worth_usd, CURRENCY_FMT),
            ("Total Shortfall (USD)", deterministic.total_shortfall_usd, CURRENCY_FMT),
            ("Lifetime Federal Tax (USD)", deterministic.total_fed_tax_usd, CURRENCY_FMT),
            ("Lifetime California Tax (USD)", deterministic.total_ca_tax_usd, CURRENCY_FMT),
            ("Lifetime ACA Net Premiums (USD)", deterministic.total_aca_premiums_usd, CURRENCY_FMT),
            ("Years Hitting 400% FPL ACA Cliff", deterministic.years_with_aca_cliff, None),
        ]
    )
    if shiller is not None:
        summary_rows.extend(
            [
                ("Shiller 1871+ Cohorts Tested", shiller.cohort_count, None),
                ("Shiller Historical Success Rate", shiller.success_rate, PCT_FMT),
                ("Shiller Worst Cohort Start Year", shiller.worst_cohort.start_year, None),
            ]
        )
    if monte_carlo is not None:
        summary_rows.extend(
            [
                ("Monte Carlo Paths", monte_carlo.paths, None),
                ("Monte Carlo Success Rate", monte_carlo.success_rate, PCT_FMT),
                (
                    "Monte Carlo Median Ending Real (USD)",
                    monte_carlo.p50_ending_real_usd,
                    CURRENCY_FMT,
                ),
                (
                    "Monte Carlo P10 Ending Real (USD)",
                    monte_carlo.p10_ending_real_usd,
                    CURRENCY_FMT,
                ),
            ]
        )
    for label, value, num_fmt in summary_rows:
        ws_sum.append([label, value])
        if num_fmt is not None:
            ws_sum.cell(row=ws_sum.max_row, column=2).number_format = num_fmt
    style_table_sheet(ws_sum)

    # 2–6. Declarative tabular audit sheets
    populate_sheet_from_specs(
        wb.create_sheet("Annual Audit Ledger"), _LEDGER_COLUMNS, deterministic.rows
    )
    populate_sheet_from_specs(wb.create_sheet("Fed vs CA Tax"), _TAX_COLUMNS, deterministic.rows)
    populate_sheet_from_specs(
        wb.create_sheet("Foreign Rental & Sec 988"), _FOREIGN_RENTAL_COLUMNS, deterministic.rows
    )
    populate_sheet_from_specs(
        wb.create_sheet("Roth Ladder"), _ROTH_LADDER_COLUMNS, deterministic.rows
    )
    populate_sheet_from_specs(
        wb.create_sheet("ACA & IRMAA"), _ACA_IRMAA_COLUMNS, deterministic.rows
    )

    # 7. Backtest & MC
    ws_sim = wb.create_sheet("Backtest & MC")
    ws_sim.append(["Section", "Year / Scenario", "Metric 1", "Metric 2", "Metric 3", "Metric 4"])
    if mortgage_comparison is not None:
        for sc in (mortgage_comparison.keep_mortgage, *mortgage_comparison.early_payoff_scenarios):
            ws_sim.append(
                [
                    "Mortgage Comparison",
                    sc.label,
                    sc.ending_net_worth_usd,
                    sc.net_worth_delta_vs_keep_usd,
                    sc.payoff_year_extra_tax_and_aca_usd,
                    sc.post_payoff_annual_housing_savings_usd,
                ]
            )
    if monte_carlo is not None:
        for yp in monte_carlo.yearly_percentiles:
            ws_sim.append(
                [
                    "Monte Carlo Percentiles (Real USD)",
                    yp.year,
                    yp.p10_real_usd,
                    yp.p50_real_usd,
                    yp.p90_real_usd,
                    yp.survival_rate,
                ]
            )
    if shiller is not None:
        for coh in shiller.cohorts:
            ws_sim.append(
                [
                    "Shiller 1871+ Cohort",
                    f"{coh.start_year}-{coh.end_year}",
                    coh.ending_real_portfolio_usd,
                    coh.min_real_withdrawal_usd,
                    coh.guardrail_cuts_count,
                    "Survived" if coh.survived else "Depleted",
                ]
            )
    style_table_sheet(ws_sim)

    return wb


def export_workbook_bytes(
    deterministic: DeterministicResult,
    *,
    shiller: ShillerBacktestResult | None = None,
    monte_carlo: MonteCarloResult | None = None,
    mortgage_comparison: MortgagePayoffComparison | None = None,
) -> bytes:
    """Serialize the 7-sheet `.xlsx` audit workbook into bytes."""
    wb = build_audit_workbook(
        deterministic,
        shiller=shiller,
        monte_carlo=monte_carlo,
        mortgage_comparison=mortgage_comparison,
    )
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def export_audit_workbook_xlsx(
    deterministic: DeterministicResult,
    output_path: Path,
    *,
    shiller: ShillerBacktestResult | None = None,
    monte_carlo: MonteCarloResult | None = None,
    mortgage_comparison: MortgagePayoffComparison | None = None,
) -> Path:
    """Write the 7-sheet `.xlsx` audit workbook to disk."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(
        export_workbook_bytes(
            deterministic,
            shiller=shiller,
            monte_carlo=monte_carlo,
            mortgage_comparison=mortgage_comparison,
        )
    )
    return output_path
