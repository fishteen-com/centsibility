"""Bank and credit-card CSV parsers with exact-Decimal parsing and deduplication.

Supported native formats (auto-detected from headers or selected explicitly):
- SFCU Checking/Savings (`sfcu`)
- Chase Checking/Savings (`chase`)
- Chase Credit Card (`chase_card`)
- Capital One Credit Card (`capital_one`)
- Discover Credit Card (`discover`) — inverted sign convention (positive = spend)
- Citi Credit Card (`citi`) — separate Debit/Credit columns + Pending row skipping
- Generic CSV Column Mapper (`custom`)
"""

from __future__ import annotations

import csv
import enum
import hashlib
import io
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

from centsibility.ingestion.bank_registry import (
    BankCsvYamlSpec,
    detect_bank_yaml_format,
    load_bank_yaml_registry,
)
from centsibility.ingestion.csv_utils import (
    clean_cell,
    normalize_header,
    parse_date_any,
    strip_bom,
)
from centsibility.money import ZERO, parse_number, quantize_cents
from centsibility.storage.models import (
    AccountKind,
    BankTransaction,
    DepositEligibility,
    EligibilityStatus,
)


class BankCsvFormat(enum.StrEnum):
    AUTO = "auto"
    SFCU = "sfcu"
    CHASE_BANK = "chase"
    CHASE_CARD = "chase_card"
    CAPITAL_ONE = "capital_one"
    DISCOVER = "discover"
    CITI = "citi"
    AMEX = "amex"
    BOFA = "bofa"
    APPLE_CARD = "apple_card"
    CUSTOM = "custom"


class BankCsvParseError(ValueError):
    """Raised when a bank or credit-card CSV cannot be parsed cleanly."""


@dataclass(frozen=True)
class GenericColumnMapping:
    """User-supplied column mapping for Generic CSV imports."""

    date_col: str
    description_col: str
    amount_col: str | None = None
    debit_col: str | None = None
    credit_col: str | None = None
    account_col: str | None = None
    category_col: str | None = None
    positive_is_spend: bool = False
    source_bank: str = "custom"
    account_name: str = "Checking"
    account_kind: AccountKind = AccountKind.BANK


@dataclass(frozen=True)
class BankCsvParseResult:
    """Parsed transactions plus format metadata and non-fatal warnings."""

    detected_format: BankCsvFormat
    transactions: list[BankTransaction]
    skipped_pending_count: int = 0
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _CardCreditTags:
    expense_type: str = ""
    eligible_expense: EligibilityStatus = EligibilityStatus.UNREVIEWED
    deposit_type: str = ""
    eligible_deposit: DepositEligibility = DepositEligibility.NONE
    is_refund_offset: bool = False


@dataclass(frozen=True)
class _NativeCsvSpec:
    """Declarative specification for a supported native bank or credit-card CSV format."""

    fmt: BankCsvFormat
    source_bank: str
    account_kind: AccountKind
    default_account: str
    required_header_sets: tuple[frozenset[str], ...]
    any_of_headers: frozenset[str] = frozenset()
    date_cols: tuple[str, ...] = ("date",)
    description_col: str = "description"
    category_col: str | None = None
    amount_col: str | None = None
    debit_col: str | None = None
    credit_col: str | None = None
    alt_debit_col: str | None = None
    alt_credit_col: str | None = None
    positive_is_spend: bool = False
    use_details_debit_flag: bool = False
    use_type_payment_flag: bool = False
    skip_pending: bool = False
    pending_label: str = ""
    account_resolver: Callable[[dict[str, str], str | None], str] | None = None
    comment_resolver: Callable[[dict[str, str]], str] | None = None

    def matches_headers(self, hdrs: set[str]) -> bool:
        if not any(req <= hdrs for req in self.required_header_sets):
            return False
        return not (self.any_of_headers and not (self.any_of_headers & hdrs))


_BANK_DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%m/%d/%y",
    "%m-%d-%Y",
    "%Y/%m/%d",
)

_CC_PAYMENT_KEYWORDS: tuple[str, ...] = (
    "AUTOPAY",
    "ONLINE PAYMENT",
    "DIRECTPAY",
    "INTERNET PAYMENT",
    "ELECTRONIC PAYMENT",
    "PAYMENT - THANK YOU",
    "PAYMENT THANK YOU",
    "AUTOMATIC PAYMENT",
    "CAPITAL ONE MOBILE PYMT",
    "CAPITAL ONE ONLINE PYMT",
    "MOBILE PAYMENT",
)


def _parse_tx_date(raw: str, *, row_num: int) -> date:
    cleaned = raw.strip()
    if not cleaned:
        raise BankCsvParseError(f"Row {row_num}: missing transaction date")
    parsed = parse_date_any(cleaned, formats=_BANK_DATE_FORMATS)
    if parsed is None:
        raise BankCsvParseError(f"Row {row_num}: unrecognized date format {raw!r}")
    return parsed


def _parse_optional_amount(raw: str | None, *, row_num: int, field: str) -> Decimal:
    cleaned = (raw or "").strip()
    if not cleaned or cleaned in {"--", "-", "N/A"}:
        return ZERO
    try:
        return quantize_cents(parse_number(cleaned))
    except ValueError as exc:
        raise BankCsvParseError(f"Row {row_num}: invalid {field} amount {raw!r}") from exc


def _looks_like_cc_payment(description: str) -> bool:
    upper = description.upper()
    return any(kw in upper for kw in _CC_PAYMENT_KEYWORDS)


def _classify_card_credit(
    description: str, *, tx_type: str = ""
) -> _CardCreditTags:
    """Classify a credit-card credit row as either an excluded CC Payment or a Refund offset."""
    if tx_type == "payment" or _looks_like_cc_payment(description):
        return _CardCreditTags(
            expense_type="CC Payment",
            eligible_expense=EligibilityStatus.EXCLUDED,
            deposit_type="CC Payment",
            eligible_deposit=DepositEligibility.NO,
            is_refund_offset=False,
        )
    return _CardCreditTags(deposit_type="Refund", is_refund_offset=True)


def _fingerprint_key(
    *,
    source_bank: str,
    account_name: str,
    tx_date: date,
    description: str,
    deposits_usd: Decimal,
    withdrawals_usd: Decimal,
) -> tuple[str, str, str, str, str, str]:
    return (
        source_bank.strip().lower(),
        " ".join(account_name.strip().lower().split()),
        tx_date.isoformat(),
        " ".join(description.strip().upper().split()),
        str(quantize_cents(deposits_usd)),
        str(quantize_cents(withdrawals_usd)),
    )


def _hash_fingerprint_key(key: tuple[str, str, str, str, str, str], occurrence_index: int) -> str:
    payload = f"{'|'.join(key)}|{occurrence_index}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def compute_import_fingerprint(
    *,
    source_bank: str,
    account_name: str,
    tx_date: date,
    description: str,
    deposits_usd: Decimal,
    withdrawals_usd: Decimal,
    occurrence_index: int = 0,
) -> str:
    """Deterministic SHA-256 fingerprint preserving legitimate same-day identical charges."""
    key = _fingerprint_key(
        source_bank=source_bank,
        account_name=account_name,
        tx_date=tx_date,
        description=description,
        deposits_usd=deposits_usd,
        withdrawals_usd=withdrawals_usd,
    )
    return _hash_fingerprint_key(key, occurrence_index)


def _assign_fingerprints(txs: list[BankTransaction]) -> list[BankTransaction]:
    """Attach sequence-aware fingerprints so overlapping re-uploads deduplicate cleanly."""
    seen_counts: dict[tuple[str, str, str, str, str, str], int] = {}
    stamped: list[BankTransaction] = []
    for tx in txs:
        key = _fingerprint_key(
            source_bank=tx.source_bank,
            account_name=tx.account_name,
            tx_date=tx.tx_date,
            description=tx.description,
            deposits_usd=tx.deposits_usd,
            withdrawals_usd=tx.withdrawals_usd,
        )
        occ = seen_counts.get(key, 0)
        seen_counts[key] = occ + 1
        fp = _hash_fingerprint_key(key, occ)
        stamped.append(tx.model_copy(update={"import_fingerprint": fp}))
    return stamped


def decode_csv_bytes(raw: bytes) -> str:
    """Decode uploaded CSV bytes cleanly (UTF-8 w/ BOM fallback to Latin-1)."""
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise BankCsvParseError("Unable to decode CSV file text.")


def detect_csv_headers(csv_text: str) -> list[str]:
    """Return the first non-empty header row from CSV text."""
    reader = csv.reader(io.StringIO(csv_text))
    for row in reader:
        cleaned = [strip_bom(cell).strip() for cell in row]
        if any(cleaned):
            return cleaned
    return []


def _sfcu_account(r: dict[str, str], override: str | None) -> str:
    if override:
        return override
    acct_num = clean_cell(r.get("account number"))
    if acct_num:
        digits = "".join(ch for ch in acct_num if ch.isdigit())
        return f"SFCU ••••{digits[-4:]}" if digits else f"SFCU {acct_num}"
    return clean_cell(r.get("account")) or "SFCU Checking"


def _capital_one_account(r: dict[str, str], override: str | None) -> str:
    if override:
        return override
    card_no = clean_cell(r.get("card no.") or r.get("card no"))
    return f"Capital One ••••{card_no[-4:]}" if card_no else "Capital One Credit Card"


def _check_comment(col: str) -> Callable[[dict[str, str]], str]:
    def _resolve(r: dict[str, str]) -> str:
        num = clean_cell(r.get(col))
        return f"Check #{num}" if num else ""

    return _resolve


_NATIVE_SPECS: tuple[_NativeCsvSpec, ...] = (
    _NativeCsvSpec(
        fmt=BankCsvFormat.SFCU,
        source_bank="sfcu",
        account_kind=AccountKind.BANK,
        default_account="SFCU Checking",
        required_header_sets=(
            frozenset({"account number", "post date", "description", "debit", "credit"}),
            frozenset({"date", "account", "description", "deposits", "withdrawals"}),
        ),
        date_cols=("post date", "date"),
        debit_col="debit",
        credit_col="credit",
        alt_debit_col="withdrawals",
        alt_credit_col="deposits",
        skip_pending=True,
        pending_label="SFCU",
        account_resolver=_sfcu_account,
        comment_resolver=_check_comment("check"),
    ),
    _NativeCsvSpec(
        fmt=BankCsvFormat.CHASE_BANK,
        source_bank="chase",
        account_kind=AccountKind.BANK,
        default_account="Chase Checking",
        required_header_sets=(
            frozenset({"details", "posting date", "description", "amount", "type"}),
        ),
        date_cols=("posting date",),
        amount_col="amount",
        use_details_debit_flag=True,
        comment_resolver=_check_comment("check or slip #"),
    ),
    _NativeCsvSpec(
        fmt=BankCsvFormat.CHASE_CARD,
        source_bank="chase_card",
        account_kind=AccountKind.CREDIT_CARD,
        default_account="Chase Credit Card",
        required_header_sets=(
            frozenset(
                {"transaction date", "post date", "description", "category", "type", "amount"}
            ),
        ),
        date_cols=("transaction date", "post date"),
        category_col="category",
        amount_col="amount",
        use_type_payment_flag=True,
        comment_resolver=lambda r: clean_cell(r.get("memo")),
    ),
    _NativeCsvSpec(
        fmt=BankCsvFormat.CAPITAL_ONE,
        source_bank="capital_one",
        account_kind=AccountKind.CREDIT_CARD,
        default_account="Capital One Credit Card",
        required_header_sets=(
            frozenset(
                {"transaction date", "posted date", "description", "category", "debit", "credit"}
            ),
        ),
        any_of_headers=frozenset({"card no.", "card no"}),
        date_cols=("transaction date", "posted date"),
        category_col="category",
        debit_col="debit",
        credit_col="credit",
        account_resolver=_capital_one_account,
    ),
    _NativeCsvSpec(
        fmt=BankCsvFormat.DISCOVER,
        source_bank="discover",
        account_kind=AccountKind.CREDIT_CARD,
        default_account="Discover Credit Card",
        required_header_sets=(
            frozenset({"post date", "description", "amount", "category"}),
        ),
        any_of_headers=frozenset({"trans. date", "trans date"}),
        date_cols=("trans. date", "trans date", "post date"),
        category_col="category",
        amount_col="amount",
        positive_is_spend=True,
    ),
    _NativeCsvSpec(
        fmt=BankCsvFormat.CITI,
        source_bank="citi",
        account_kind=AccountKind.CREDIT_CARD,
        default_account="Citi Credit Card",
        required_header_sets=(
            frozenset({"status", "date", "description", "debit", "credit"}),
        ),
        date_cols=("date",),
        debit_col="debit",
        credit_col="credit",
        skip_pending=True,
        pending_label="Citi",
        comment_resolver=lambda r: (
            f"Cardholder: {m}" if (m := clean_cell(r.get("member name"))) else ""
        ),
    ),
    _NativeCsvSpec(
        fmt=BankCsvFormat.AMEX,
        source_bank="amex",
        account_kind=AccountKind.CREDIT_CARD,
        default_account="American Express",
        required_header_sets=(
            frozenset({"date", "description", "card member", "account #", "amount"}),
            frozenset({"date", "description", "amount", "extended details", "category"}),
        ),
        date_cols=("date",),
        category_col="category",
        amount_col="amount",
        positive_is_spend=True,
        comment_resolver=lambda r: clean_cell(r.get("card member") or r.get("extended details")),
    ),
    _NativeCsvSpec(
        fmt=BankCsvFormat.BOFA,
        source_bank="bofa",
        account_kind=AccountKind.CREDIT_CARD,
        default_account="Bank of America",
        required_header_sets=(
            frozenset({"posted date", "reference number", "payee", "address", "amount"}),
        ),
        date_cols=("posted date",),
        description_col="payee",
        amount_col="amount",
        comment_resolver=lambda r: clean_cell(r.get("address")),
    ),
    _NativeCsvSpec(
        fmt=BankCsvFormat.APPLE_CARD,
        source_bank="apple_card",
        account_kind=AccountKind.CREDIT_CARD,
        default_account="Apple Card",
        required_header_sets=(
            frozenset(
                {
                    "transaction date",
                    "clearing date",
                    "description",
                    "merchant",
                    "category",
                    "type",
                    "amount (usd)",
                }
            ),
        ),
        date_cols=("transaction date", "clearing date"),
        category_col="category",
        amount_col="amount (usd)",
        positive_is_spend=True,
        use_type_payment_flag=True,
        comment_resolver=lambda r: clean_cell(r.get("purchased by")),
    ),
)

_NATIVE_SPEC_BY_FORMAT: dict[BankCsvFormat, _NativeCsvSpec] = {
    spec.fmt: spec for spec in _NATIVE_SPECS
}


def detect_bank_csv_format(headers: list[str]) -> BankCsvFormat | None:
    """Auto-detect native bank/credit-card CSV format from header names."""
    hdrs = {normalize_header(h) for h in headers if h.strip()}
    if not hdrs:
        return None
    for spec in _NATIVE_SPECS:
        if spec.matches_headers(hdrs):
            return spec.fmt
    return None


def _read_dict_rows(csv_text: str) -> tuple[list[str], list[tuple[int, dict[str, str]]]]:
    """Parse CSV into `(raw_headers, [(line_num, normalized_row_dict), ...])`."""
    reader = csv.reader(io.StringIO(csv_text))
    raw_headers: list[str] = []
    header_line = 0
    for idx, row in enumerate(reader, start=1):
        if any(cell.strip() for cell in row):
            raw_headers = [strip_bom(cell).strip() for cell in row]
            header_line = idx
            break
    if not raw_headers:
        raise BankCsvParseError("CSV file is empty.")

    norm_headers = [normalize_header(h) for h in raw_headers]
    rows: list[tuple[int, dict[str, str]]] = []
    for line_offset, row in enumerate(reader, start=header_line + 1):
        if not any(cell.strip() for cell in row):
            continue
        mapped: dict[str, str] = {}
        for col_idx, norm_key in enumerate(norm_headers):
            if not norm_key:
                continue
            val = row[col_idx] if col_idx < len(row) else ""
            if norm_key not in mapped or not mapped[norm_key]:
                mapped[norm_key] = val
        rows.append((line_offset, mapped))
    return raw_headers, rows


def _make_tx(
    *,
    source_bank: str,
    account_name: str,
    account_kind: AccountKind,
    tx_date: date,
    description: str,
    issuer_category: str = "",
    deposits_usd: Decimal = ZERO,
    withdrawals_usd: Decimal = ZERO,
    tags: _CardCreditTags | None = None,
    comments: str = "",
) -> BankTransaction:
    t = tags or _CardCreditTags()
    return BankTransaction(
        id=uuid.uuid4().hex,
        tax_year=tx_date.year,
        source_bank=source_bank,
        account_name=account_name[:120],
        account_kind=account_kind,
        tx_date=tx_date,
        description=description[:500],
        issuer_category=issuer_category[:120],
        deposits_usd=quantize_cents(deposits_usd),
        deposit_type=t.deposit_type[:120],
        eligible_deposit=t.eligible_deposit,
        withdrawals_usd=quantize_cents(withdrawals_usd),
        expense_type=t.expense_type[:120],
        eligible_expense=t.eligible_expense,
        is_refund_offset=t.is_refund_offset,
        comments=comments[:500],
    )


def _parse_with_spec(
    rows: list[tuple[int, dict[str, str]]],
    spec: _NativeCsvSpec,
    *,
    account_name_override: str | None,
) -> BankCsvParseResult:
    txs: list[BankTransaction] = []
    skipped_pending = 0
    for row_num, r in rows:
        if spec.skip_pending and clean_cell(r.get("status")).lower() == "pending":
            skipped_pending += 1
            continue

        raw_date = ""
        for col in spec.date_cols:
            raw_date = r.get(col) or ""
            if raw_date.strip():
                break
        tx_date = _parse_tx_date(raw_date, row_num=row_num)
        desc = clean_cell(r.get(spec.description_col))
        if not desc:
            raise BankCsvParseError(f"Row {row_num}: missing Description")

        acct = (
            spec.account_resolver(r, account_name_override)
            if spec.account_resolver is not None
            else (account_name_override or spec.default_account)
        )
        issuer_cat = clean_cell(r.get(spec.category_col)) if spec.category_col else ""

        if spec.amount_col is not None:
            amt = _parse_optional_amount(r.get(spec.amount_col), row_num=row_num, field="Amount")
            if amt == ZERO:
                continue
            if spec.use_details_debit_flag:
                details = clean_cell(r.get("details")).upper()
                is_spend = amt < ZERO or (amt > ZERO and details == "DEBIT")
            elif spec.positive_is_spend:
                is_spend = amt > ZERO
            else:
                is_spend = amt < ZERO
            wdr, dep = (abs(amt), ZERO) if is_spend else (ZERO, abs(amt))
        else:
            if (spec.debit_col and spec.debit_col in r) or (
                spec.credit_col and spec.credit_col in r
            ):
                d_col, c_col = spec.debit_col, spec.credit_col
                d_label, c_label = "Debit", "Credit"
            else:
                d_col, c_col = spec.alt_debit_col, spec.alt_credit_col
                d_label, c_label = "Withdrawals", "Deposits"
            wdr = (
                abs(_parse_optional_amount(r.get(d_col), row_num=row_num, field=d_label))
                if d_col
                else ZERO
            )
            dep = (
                abs(_parse_optional_amount(r.get(c_col), row_num=row_num, field=c_label))
                if c_col
                else ZERO
            )
            if dep == ZERO and wdr == ZERO:
                continue

        tags: _CardCreditTags | None = None
        if spec.account_kind is AccountKind.CREDIT_CARD and dep > ZERO and wdr == ZERO:
            tx_type = clean_cell(r.get("type")).lower() if spec.use_type_payment_flag else ""
            tags = _classify_card_credit(desc, tx_type=tx_type)

        comments = spec.comment_resolver(r) if spec.comment_resolver is not None else ""
        txs.append(
            _make_tx(
                source_bank=spec.source_bank,
                account_name=acct,
                account_kind=spec.account_kind,
                tx_date=tx_date,
                description=desc,
                issuer_category=issuer_cat,
                deposits_usd=dep,
                withdrawals_usd=wdr,
                tags=tags,
                comments=comments,
            )
        )

    warnings: list[str] = []
    if skipped_pending > 0:
        warnings.append(
            f"Skipped {skipped_pending} Pending {spec.pending_label} transaction(s); "
            "re-import after posting."
        )
    return BankCsvParseResult(
        detected_format=spec.fmt,
        transactions=_assign_fingerprints(txs),
        skipped_pending_count=skipped_pending,
        warnings=tuple(warnings),
    )


def _parse_custom(
    rows: list[tuple[int, dict[str, str]]],
    *,
    mapping: GenericColumnMapping,
    account_name_override: str | None,
) -> BankCsvParseResult:
    date_key = normalize_header(mapping.date_col)
    desc_key = normalize_header(mapping.description_col)
    amt_key = normalize_header(mapping.amount_col) if mapping.amount_col else None
    debit_key = normalize_header(mapping.debit_col) if mapping.debit_col else None
    credit_key = normalize_header(mapping.credit_col) if mapping.credit_col else None
    acct_key = normalize_header(mapping.account_col) if mapping.account_col else None
    cat_key = normalize_header(mapping.category_col) if mapping.category_col else None

    if not date_key or not desc_key:
        raise BankCsvParseError("Generic CSV mapping requires both Date and Description columns.")
    if not amt_key and not (debit_key or credit_key):
        raise BankCsvParseError(
            "Generic CSV mapping requires either an Amount column or Debit/Credit columns."
        )

    source_bank = clean_cell(mapping.source_bank).lower() or "custom"
    txs: list[BankTransaction] = []
    for row_num, r in rows:
        tx_date = _parse_tx_date(r.get(date_key, ""), row_num=row_num)
        desc = clean_cell(r.get(desc_key))
        if not desc:
            raise BankCsvParseError(f"Row {row_num}: missing Description")
        acct = (
            account_name_override
            or (clean_cell(r.get(acct_key)) if acct_key else "")
            or mapping.account_name
            or "Account"
        )
        issuer_cat = clean_cell(r.get(cat_key)) if cat_key else ""

        if amt_key:
            amt = _parse_optional_amount(
                r.get(amt_key), row_num=row_num, field=mapping.amount_col or "Amount"
            )
            if amt == ZERO:
                continue
            is_spend = (amt > ZERO) if mapping.positive_is_spend else (amt < ZERO)
            wdr, dep = (abs(amt), ZERO) if is_spend else (ZERO, abs(amt))
        else:
            wdr = (
                abs(_parse_optional_amount(r.get(debit_key), row_num=row_num, field="Debit"))
                if debit_key
                else ZERO
            )
            dep = (
                abs(_parse_optional_amount(r.get(credit_key), row_num=row_num, field="Credit"))
                if credit_key
                else ZERO
            )
            if wdr == ZERO and dep == ZERO:
                continue

        tags = (
            _classify_card_credit(desc)
            if (mapping.account_kind is AccountKind.CREDIT_CARD and dep > ZERO and wdr == ZERO)
            else None
        )
        txs.append(
            _make_tx(
                source_bank=source_bank,
                account_name=acct,
                account_kind=mapping.account_kind,
                tx_date=tx_date,
                description=desc,
                issuer_category=issuer_cat,
                deposits_usd=dep,
                withdrawals_usd=wdr,
                tags=tags,
            )
        )
    return BankCsvParseResult(
        detected_format=BankCsvFormat.CUSTOM,
        transactions=_assign_fingerprints(txs),
    )


def _yaml_spec_to_native(spec: BankCsvYamlSpec) -> _NativeCsvSpec:
    """Adapt a declarative YAML bank format spec into the shared `_NativeCsvSpec` runner."""
    return _NativeCsvSpec(
        fmt=BankCsvFormat.CUSTOM,
        source_bank=spec.source_bank,
        account_kind=spec.account_kind,
        default_account=spec.default_account,
        required_header_sets=(spec.required_headers,),
        date_cols=(spec.date_col,),
        description_col=spec.description_col,
        category_col=spec.category_col,
        amount_col=spec.amount_col,
        debit_col=spec.debit_col,
        credit_col=spec.credit_col,
        positive_is_spend=spec.positive_is_spend,
    )


def parse_bank_csv(
    csv_text: str,
    *,
    fmt: BankCsvFormat | str = BankCsvFormat.AUTO,
    account_name_override: str | None = None,
    custom_mapping: GenericColumnMapping | None = None,
    extra_yaml_path: Path | None = None,
) -> BankCsvParseResult:
    """Parse a bank or credit-card CSV string into canonical exact-Decimal transactions."""
    raw_headers, rows = _read_dict_rows(csv_text)
    override = clean_cell(account_name_override) or None

    fmt_str = fmt.value if isinstance(fmt, BankCsvFormat) else str(fmt).strip().lower()
    resolved_native: BankCsvFormat | None = None
    yaml_spec: BankCsvYamlSpec | None = None

    if fmt_str == BankCsvFormat.AUTO.value:
        detected = detect_bank_csv_format(raw_headers)
        if detected is not None:
            resolved_native = detected
        else:
            yaml_spec = detect_bank_yaml_format(raw_headers, extra_yaml_path=extra_yaml_path)
            if yaml_spec is None:
                raise BankCsvParseError(
                    "Could not auto-detect bank/card CSV format from headers "
                    f"({', '.join(raw_headers[:8])}). "
                    "Select Generic CSV Mapper to map columns manually."
                )
    elif fmt_str == BankCsvFormat.CUSTOM.value:
        if custom_mapping is None:
            raise BankCsvParseError("Generic CSV Mapper requires column mapping fields.")
        return _parse_custom(rows, mapping=custom_mapping, account_name_override=override)
    else:
        try:
            resolved_native = BankCsvFormat(fmt_str)
        except ValueError:
            yaml_reg = load_bank_yaml_registry(extra_yaml_path=extra_yaml_path)
            yaml_spec = yaml_reg.get(fmt_str)
            if yaml_spec is None:
                raise BankCsvParseError(f"Unsupported bank CSV format: {fmt}") from None

    if yaml_spec is not None:
        hdrs = {normalize_header(h) for h in raw_headers if h.strip()}
        if fmt_str != BankCsvFormat.AUTO.value and not yaml_spec.matches_headers(hdrs):
            raise BankCsvParseError(
                f"CSV headers ({', '.join(raw_headers[:8])}) do not match "
                f"{yaml_spec.id} format."
            )
        native_adapted = _yaml_spec_to_native(yaml_spec)
        return _parse_with_spec(rows, native_adapted, account_name_override=override)

    assert resolved_native is not None
    spec = _NATIVE_SPEC_BY_FORMAT.get(resolved_native)
    if spec is None:
        raise BankCsvParseError(f"Unsupported bank CSV format: {resolved_native}")

    # Validate required headers exist when an explicit native format was selected
    if fmt_str != BankCsvFormat.AUTO.value:
        hdrs = {normalize_header(h) for h in raw_headers if h.strip()}
        if not spec.matches_headers(hdrs):
            raise BankCsvParseError(
                f"CSV headers ({', '.join(raw_headers[:8])}) do not match "
                f"{resolved_native.value} format."
            )

    return _parse_with_spec(rows, spec, account_name_override=override)


def is_ofx_payload(text: str, filename: str = "") -> bool:
    """Return True if the uploaded file looks like an OFX / QFX statement."""
    lower_name = (filename or "").strip().lower()
    if lower_name.endswith((".ofx", ".qfx")):
        return True
    head = text[:500].upper()
    return "<OFX>" in head or "OFXHEADER:" in head


def _parse_ofx_date(raw: str) -> date:
    import re

    digits = re.sub(r"[^0-9]", "", raw.strip())
    if len(digits) < 8:
        raise BankCsvParseError(f"Invalid OFX date: {raw!r}")
    return date(int(digits[0:4]), int(digits[4:6]), int(digits[6:8]))


def parse_ofx_statement_text(
    raw_text: str,
    *,
    account_name_override: str | None = None,
) -> BankCsvParseResult:
    """Parse an OFX v2 (XML) or OFX v1 (SGML) bank/credit-card statement safely."""
    import re
    import xml.etree.ElementTree as ET

    text = raw_text.strip()
    if not text:
        raise BankCsvParseError("Uploaded OFX/QFX file is empty.")
    upper_text = text.upper()
    if "<!DOCTYPE" in upper_text or "<!ENTITY" in upper_text:
        raise BankCsvParseError("OFX/QFX files with XML DTD or entity declarations are forbidden.")

    is_cc = "<CREDITCARDMSGSRSV1>" in upper_text or "<CCSTMTRS>" in upper_text
    acct_kind = AccountKind.CREDIT_CARD if is_cc else AccountKind.BANK
    default_acct = "Credit Card (OFX)" if is_cc else "Bank Account (OFX)"
    acct_name = clean_cell(account_name_override) or default_acct

    entries: list[tuple[date, str, Decimal, str]] = []
    warnings: list[str] = []

    # Try XML OFX v2 first (DTD/ENTITY already rejected above)
    xml_start = upper_text.find("<OFX>")
    parsed_xml = False
    if xml_start >= 0:
        try:
            root = ET.fromstring(text[xml_start:])  # noqa: S314
            parsed_xml = True
            acct_id_el = root.find(".//ACCTID")
            if acct_id_el is not None and acct_id_el.text and not account_name_override:
                last4 = acct_id_el.text.strip()[-4:]
                acct_name = f"{'Card' if is_cc else 'Account'} ••••{last4}"
            for stmt in root.findall(".//STMTTRN"):
                dt_raw = (stmt.findtext("DTPOSTED") or "").strip()
                amt_raw = (stmt.findtext("TRNAMT") or "").strip()
                name_raw = (stmt.findtext("NAME") or "").strip()
                memo_raw = (stmt.findtext("MEMO") or "").strip()
                if not dt_raw or not amt_raw:
                    continue
                desc = name_raw or memo_raw or "OFX Transaction"
                note = memo_raw if (memo_raw and memo_raw != desc) else ""
                entries.append((_parse_ofx_date(dt_raw), desc, parse_number(amt_raw), note))
        except Exception:
            parsed_xml = False

    # Fallback: OFX v1 SGML (<STMTTRN>...</STMTTRN> with unclosed leaf tags)
    if not parsed_xml:
        acct_m = re.search(r"<ACCTID>([^<\r\n]+)", text, re.I)
        if acct_m and not account_name_override:
            last4 = acct_m.group(1).strip()[-4:]
            acct_name = f"{'Card' if is_cc else 'Account'} ••••{last4}"
        blocks = re.findall(r"<STMTTRN>(.*?)</STMTTRN>", text, re.I | re.S)
        for blk in blocks:
            dt_m = re.search(r"<DTPOSTED>([^<\r\n]+)", blk, re.I)
            amt_m = re.search(r"<TRNAMT>([^<\r\n]+)", blk, re.I)
            name_m = re.search(r"<NAME>([^<\r\n]+)", blk, re.I)
            memo_m = re.search(r"<MEMO>([^<\r\n]+)", blk, re.I)
            if not dt_m or not amt_m:
                continue
            name_raw = name_m.group(1).strip() if name_m else ""
            memo_raw = memo_m.group(1).strip() if memo_m else ""
            desc = name_raw or memo_raw or "OFX Transaction"
            note = memo_raw if (memo_raw and memo_raw != desc) else ""
            entries.append(
                (_parse_ofx_date(dt_m.group(1)), desc, parse_number(amt_m.group(1)), note)
            )

    if not entries:
        raise BankCsvParseError("No <STMTTRN> transactions found in the uploaded OFX/QFX file.")

    txs: list[BankTransaction] = []
    for tx_dt, desc, amt, note in entries:
        if amt == ZERO:
            continue
        wdr, dep = (abs(amt), ZERO) if amt < ZERO else (ZERO, abs(amt))
        tags = (
            _classify_card_credit(desc, tx_type="")
            if (acct_kind is AccountKind.CREDIT_CARD and dep > ZERO and wdr == ZERO)
            else None
        )
        txs.append(
            _make_tx(
                source_bank="ofx",
                account_name=acct_name,
                account_kind=acct_kind,
                tx_date=tx_dt,
                description=desc,
                issuer_category="",
                withdrawals_usd=wdr,
                deposits_usd=dep,
                tags=tags,
                comments=note,
            )
        )

    return BankCsvParseResult(
        detected_format=BankCsvFormat.CUSTOM,
        transactions=_assign_fingerprints(txs),
        skipped_pending_count=0,
        warnings=tuple(warnings),
    )
