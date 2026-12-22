# Tax, Real Estate, and ACA Methodology

All domain calculations in `src/centsibility/domain/` use exact `Decimal` arithmetic quantized to cents (`ROUND_HALF_UP`). IEEE-754 `float64` is confined strictly to the vectorized 10,000-path NumPy Monte Carlo kernel.

---

## 1. US Federal + California State Taxes (`domain/taxes_us_ca.py`)

- **Filing Status Support:** Full 2026 inflation-indexed Federal, California FTB, and CMS IRMAA tables in `data/tax_tables_2026.yaml` for **Married Filing Jointly (`MFJ`)**, **Single**, **Head of Household (`HOH`)**, and **Married Filing Separately (`MFS`)**.
- **OBBBA 2025–2029 Provisions:**
  - **Senior Additional Deduction (2025–2028):** `\$6,000` per taxpayer age 65+ (in addition to standard or itemized deduction), phasing out at `6%` above `\$150,000` MAGI (`MFJ`) / `\$75,000` (`Single`/`HOH`; ineligible for `MFS`), sunsetting in `2029`.
  - **SALT Cap Schedule (2025–2029):** `\$40,000` (`2025`), growing `1%/yr` through `2029` (halved for `MFS`), phasing down by `30%` of MAGI above `\$500,000` (halved for `MFS`) to a `\$10,000` floor, reverting to `\$10,000` in `2030+`.
- **Schedule D Capital Loss Netting & Carryforward (IRC §1211(b)):** Short-term and long-term gains/losses net in Schedule D order (applying prior ST/LT carryforwards first). Net capital losses deductible against ordinary income are capped at `\$3,000/yr` (`\$1,500` `MFS`) with unused ST/LT losses carried forward year to year.
- **Capital Gains Parity in California:** Federal LTCG and Qualified Dividends stack on top of ordinary taxable income across `0% / 15% / 20%` brackets. California FTB taxes **all** capital gains (STCG + LTCG) and dividends as ordinary income (`1%–12.3%`).
- **California Exemption Credit Phaseout & 1% MHSA:** Personal exemption credits phase down by `\$6` per `\$2,500` (`\$1,250` `MFS`) above CA AGI thresholds (`\$505,208` MFJ / `\$252,603` Single / `\$378,910` HOH). California also levies an unindexed `1%` Mental Health Services Tax on CA taxable income strictly exceeding `\$1,000,000` (top marginal rate `13.3%`).
- **Federal NIIT (IRC §1411):** Unindexed `3.8%` on `min(Net Investment Income, max(0, MAGI - \$250,000))` for MFJ (`\$200,000` Single/HOH; `\$125,000` MFS).
- **Social Security (IRC §86):** Up to `85%` taxable federally via unindexed provisional income thresholds (`\$32k / \$44k` MFJ; `\$25k / \$34k` Single/HOH; `\$0` MFS). **0% taxable in California.** Nontaxable Social Security is added back when computing ACA MAGI.
- **US Treasury & Municipal Bond Interest (CA FTB):** Direct US Treasuries are `100%` CA-exempt; qualifying Treasury ETFs must hold `>= 50%` US federal obligations (`< 50%` receives `0%` CA exemption). Non-California municipal bond interest is added back to CA AGI (CA exempts only California-issued munis).
- **California HSA Non-Conformity & Non-Qualified HSA Draws:** Annual CA tax drag is computed on dividends, interest, and realized turnover gains inside HSAs (`\$0` federal tax impact). Unreceipted/non-qualified HSA withdrawals are taxed federally as ordinary income plus a **20% Federal penalty** before age 65 (`0%` penalty at age 65+), and excluded from CA AGI since California already taxes HSA earnings annually.
- **Taxable Dividend Yield Resolution (`storage/db.py`, `simulation/deterministic.py`):** When a taxable brokerage account has at least one tax lot with a refreshed trailing dividend yield (via **Refresh Live Prices & Dividends** on `/setup/lots`), Centsibility computes the value-weighted dividend yield across all lots in that account and overrides the static account-level `dividend_yield` (falling back to the static yield only when no lot yields exist). In multi-year projections, that starting value-weighted yield is applied as a blended yield to the remaining taxable balance each year.
- **Form 8606 Pro-Rata Rule:** Per-person nondeductible Traditional IRA basis reduces the taxable share of Traditional IRA withdrawals/conversions proportionally across aggregate Traditional/Rollover/SEP IRA balances (strictly excluding 401(k)/403(b) balances per IRC §408(d)(2)).
- **SECURE 2.0 RMDs & Medicare IRMAA:** RMDs begin at age 73 (born 1951–1959) or age 75 (born 1960+) using the IRS Uniform Lifetime Table (`data/irs_ult.yaml`), weighted per-owner; Roth accounts have `\$0` RMD. Medicare Part B base premiums and IRMAA Part B + Part D cliff surcharges use a strict **2-year MAGI lookback** (`Fed AGI + tax-exempt muni interest`), seeded by user-configured prior-2-year MAGIs for Years 1–2 and prorated by Medicare-eligible months in turning-65 years.

---

## 2. Real Estate (`domain/real_estate.py`)

### Primary Residence (California)
- **Mortgage P&I & ARM Reset:** Fixed nominal monthly payment (`0%` inflation) terminating strictly after `payoff_date`. Adjustable-Rate Mortgages (ARMs) re-amortize remaining balance over remaining months at `arm_reset_date` honoring initial, periodic, lifetime caps and floor. Deductible interest respects the `\$750k` Federal acquisition debt cap vs. `\$1M` California cap (including eligible home-improvement HELOC interest).
- **CA Property Tax (Prop 13) & Carrying Costs:** Assessed value growth capped at `min(CPI, 2.0%)` annually (or `0%` if user disables housing inflation); insurance & maintenance grow at `CPI + spread` (or `0%`).
- **Home Sale & IRC §121 Exclusion:** Models selling costs, mortgage/HELOC payoff, purchase price + `capital_improvements_usd` adjusted basis, `\$500k` MFJ / `\$250k` Single §121 exclusion, and replacement housing.
- **Early Payoff vs. Keep Comparison:** Evaluates multi-decade deterministic net worth delta, payoff-year capital gains/ACA cliff drag, and post-payoff annual housing outflow savings.

### Out-of-Country Rental Property
- **Cash Flow vs. Schedule E:** Cash flow deducts full P&I, OpEx, and local foreign income tax in native currency before USD conversion. Schedule E deducts interest only, OpEx, and straight-line ADS depreciation.
- **Dual Straight-Line ADS Depreciation (Mid-Month, Excluding Land):**
  - Federal: **30-year** ADS for properties placed in service on/after `2018-01-01` (40-year pre-2018).
  - California FTB non-conformity: **40-year** ADS.
- **Aggregate Form 8582 / FTB 3801 PAL & IRC §469(i) Allowance:** Passive income/losses aggregate across all rental properties before applying the `\$25,000` active-participation allowance (phasing out 50% between `\$100k` and `\$150k` MAGI, `\$0` for MFS living together). Remaining passive losses suspend separately for Federal and California and release against future passive income or disposition.
- **Foreign Tax Credit (Form 1116) vs. CA (R&TC §17220):** Federal FTC is capped at `Fed_Pre_Credit_Tax * (Foreign_Taxable / Worldwide_Taxable)` with unused credits carried forward. Under California **R&TC §17220**, California allows **neither a Foreign Tax Credit nor an itemized deduction** for foreign income taxes paid.
- **IRC Section 988 Ordinary FX Gain/Loss:** Computed on every foreign-currency mortgage principal paydown, refinance, or sale as `Principal_Native * (Origination_FX - Payment_FX)` with automated threshold warnings.

---

## 3. Covered California ACA & Pre-59.5 Liquidity Gate (`domain/aca_covered_ca.py`, `liquidity_gate.py`, `withdrawal_solver.py`)

- **Covered California (Pre-65):** Age-rated Silver benchmark (SLCSP) using the CMS 3:1 age curve (`data/cms_age_curve.yaml`) for members `< 65`, prorated by pre-65 months in turning-65 years, and skipped during `employer_coverage_until_year` years. Households at or below **138% FPL** route to **Medi-Cal** (`\$0` net premium, `\$0` PTC). Defaults to the post-2025 **400% FPL subsidy cliff** with a toggle (`enhanced_8_5_cap_enabled`) to model restoration of the 8.5% income cap, plus CSR tiers (`94% / 87% / 73% / Standard`).
- **Pre-59.5 Liquidity Gate & Roth 5-Year Ladder:** Prioritizes `\$0`-MAGI penalty-free cash (cash/Treasury buffer, high-basis taxable lots, original Roth contributions, seasoned 5-year conversion cohorts unlocking Jan 1 of `tax_year + 5`), optional Rule of 55 (`401(k)` and `403(b)`, calendar-year separation check) and 72(t) SEPP exemptions, and applies `10% Fed + 2.5% CA` early penalties to any forced unexempt draws.
- **Cliff-Aware Fixed-Point Gross-Up Solver & ACA MAGI Audit Breakdown:** Evaluates MAGI-capped Regime A (staying beneath `target_fpl_ceiling_pct`, filling spare headroom with Roth ladder conversions while protecting the 0% LTCG band, NIIT threshold, and IRMAA cliffs) against uncapped Regime B to avoid oscillating across the 400% FPL cliff while verifying independent balance-sheet cash-flow conservation (`<= \$0.01`). Every expanded year row exposes `aca_magi_breakdown`, listing each countable income line item (earned income, Treasury/cash interest, qualified & ordinary dividends, Schedule D net gain or `-\$3,000` loss cap, Traditional draws, Roth conversions, Schedule E, §988 FX, muni interest, and 100% of gross Social Security) summing penny-for-penny to `Total ACA MAGI`.
