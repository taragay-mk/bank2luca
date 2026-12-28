"""Banka ekstresi okuma, yön çözümleme ve döviz geri-dönüş (fallback) ayrıştırıcısı."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from bank2luca.models import ProfileConfig, StatementRow
from bank2luca.pdf_reader import read_pdf_statement
from bank2luca.sanitizer import (
    build_clean_description,
    extract_exchange_rate,
    extract_fx_exchange_details,
    extract_own_company_name,
)
from bank2luca.tabular import (
    clean_reference,
    find_header_row,
    map_header_indices,
    parse_date,
    parse_turkish_decimal,
    read_tabular_rows,
)

__all__ = [
    "_build_statement_row",
    "_direction_from_ba_flag",
    "_resolve_amount_and_direction",
    "apply_bank_currency_fallback",
    "check_running_balance_continuity",
    "parse_statement_file",
    "parse_statement_file_with_warnings",
]


def _cell_at(row: Sequence[Any], idx: int | None) -> Any:
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _is_blank_or_dash(value: Any) -> bool:
    if value is None:
        return True
    text = str(value).strip()
    return not text or text in ("-", "—")


def _direction_from_ba_flag(raw_flag: Any) -> str | None:
    """Banka ekstresi B/A sütununu muhasebe yönüne çevirir (`A` -> `in`, `B` -> `out`)."""
    if raw_flag is None:
        return None
    token = str(raw_flag).strip().upper()
    if not token:
        return None
    if token in ("A", "ALACAK", "C", "CREDIT", "GIRIS", "GİRİŞ", "+"):
        return "in"
    if token in ("B", "BORC", "BORÇ", "D", "DEBIT", "CIKIS", "ÇIKIŞ", "-"):
        return "out"
    return None


def _resolve_split_amount(
    raw_row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
) -> tuple[tuple[Decimal, str] | None, str | None]:
    raw_debit = _cell_at(raw_row, mapping.get("debit"))
    raw_credit = _cell_at(raw_row, mapping.get("credit"))
    debit_parsed = parse_turkish_decimal(raw_debit)
    credit_parsed = parse_turkish_decimal(raw_credit)
    if (not _is_blank_or_dash(raw_debit) and debit_parsed is None) or (
        not _is_blank_or_dash(raw_credit) and credit_parsed is None
    ):
        return None, "bad_amount"
    debit = debit_parsed or Decimal("0.00")
    credit = credit_parsed or Decimal("0.00")
    if debit > 0 and credit > 0:
        return None, "both_debit_credit"
    if debit > 0 and credit == 0:
        return (debit, "in" if profile.debit_is_inflow else "out"), None
    if credit > 0 and debit == 0:
        return (credit, "out" if profile.debit_is_inflow else "in"), None
    return None, None


def _resolve_amount_and_direction_with_reason(
    raw_row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
) -> tuple[tuple[Decimal, str] | None, str | None]:
    if profile.mode == "split_columns":
        return _resolve_split_amount(raw_row, mapping, profile)

    raw_amount = _cell_at(raw_row, mapping.get("amount"))
    if _is_blank_or_dash(raw_amount):
        return None, None
    amount = parse_turkish_decimal(raw_amount)
    if amount is None:
        return None, "bad_amount"
    if amount == 0:
        return None, None
    ba_direction = _direction_from_ba_flag(_cell_at(raw_row, mapping.get("direction")))
    if ba_direction is not None:
        return (abs(amount), ba_direction), None
    if amount > 0:
        return (abs(amount), "in" if profile.positive_is_inflow else "out"), None
    return (abs(amount), "out" if profile.positive_is_inflow else "in"), None


def _resolve_amount_and_direction(
    raw_row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
) -> tuple[Decimal, str] | None:
    resolved, _ = _resolve_amount_and_direction_with_reason(raw_row, mapping, profile)
    return resolved


def _format_drop_warnings(counts: dict[str, int], first_rows: dict[str, int]) -> list[str]:
    labels = {
        "bad_date": "tarih ayrıştırılamadı",
        "bad_amount": "tutar ayrıştırılamadı",
        "both_debit_credit": "hem Borç hem Alacak dolu",
    }
    warnings: list[str] = []
    for reason_key, label in labels.items():
        cnt = counts.get(reason_key, 0)
        if cnt > 0:
            first_row = first_rows[reason_key]
            warnings.append(f"{cnt} satır atlandı: {label} (ilk satır: {first_row}).")
    return warnings


def parse_statement_file_with_warnings(
    path: Path,
    profile: ProfileConfig,
) -> tuple[list[StatementRow], list[str]]:
    """Banka ekstresini ayrıştırır ve atlanan anomalili satır uyarılarını birlikte döndürür."""
    if path.suffix.lower() == ".pdf":
        pdf_res = read_pdf_statement(path)
        return pdf_res.rows, list(pdf_res.warnings)
    raw_rows = read_tabular_rows(path, encoding=profile.encoding, delimiter=profile.delimiter)
    if profile.skip_rows > 0:
        raw_rows = raw_rows[profile.skip_rows :]
    if not raw_rows:
        return [], []

    required_groups: list[tuple[str, ...]] = [profile.columns.get("date", ("tarih",))]
    if profile.mode == "split_columns":
        required_groups.append(profile.columns.get("debit", ("borc",)))
        required_groups.append(profile.columns.get("credit", ("alacak",)))
    else:
        required_groups.append(profile.columns.get("amount", ("tutar",)))

    header_info = find_header_row(raw_rows, required_groups, min_matches=2)
    if header_info is None:
        return [], []
    header_idx, headers = header_info
    mapping = map_header_indices(headers, profile.columns)
    if "date" not in mapping:
        return [], []

    own_company = extract_own_company_name(raw_rows[:header_idx])
    parsed_rows: list[StatementRow] = []
    drop_counts: dict[str, int] = {}
    first_drop_rows: dict[str, int] = {}
    for row_num, raw_row in enumerate(raw_rows[header_idx + 1 :], start=1):
        parsed, drop_reason = _build_statement_row_with_reason(
            raw_row=raw_row,
            mapping=mapping,
            profile=profile,
            row_num=row_num,
            source_name=path.name,
            own_company=own_company,
        )
        if parsed is not None:
            parsed_rows.append(parsed)
        elif drop_reason is not None:
            drop_counts[drop_reason] = drop_counts.get(drop_reason, 0) + 1
            first_drop_rows.setdefault(drop_reason, row_num)
    return parsed_rows, _format_drop_warnings(drop_counts, first_drop_rows)


def parse_statement_file(path: Path, profile: ProfileConfig) -> list[StatementRow]:
    """Banka ekstresini profile göre normalize `StatementRow` listesine dönüştürür."""
    rows, _ = parse_statement_file_with_warnings(path, profile)
    return rows


def _build_statement_row_with_reason(
    raw_row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
    row_num: int,
    source_name: str,
    own_company: str,
) -> tuple[StatementRow | None, str | None]:
    raw_date = _cell_at(raw_row, mapping.get("date"))
    if _is_blank_or_dash(raw_date):
        return None, None
    txn_date = parse_date(raw_date, formats=profile.date_formats)
    if txn_date is None:
        return None, "bad_date"
    amt_dir, amt_reason = _resolve_amount_and_direction_with_reason(raw_row, mapping, profile)
    if amt_dir is None:
        return None, amt_reason
    amount, direction = amt_dir
    raw_desc = _cell_at(raw_row, mapping.get("description"))
    description = str(raw_desc).strip() if raw_desc is not None else ""
    raw_counterparty = _cell_at(raw_row, mapping.get("counterparty"))
    explicit_counterparty = str(raw_counterparty).strip() if raw_counterparty is not None else ""
    if explicit_counterparty.isdigit():
        explicit_counterparty = ""
    raw_currency = _cell_at(raw_row, mapping.get("currency"))
    currency_explicit = raw_currency is not None and bool(str(raw_currency).strip())
    currency = str(raw_currency).strip().upper() if currency_explicit else profile.default_currency
    balance = parse_turkish_decimal(_cell_at(raw_row, mapping.get("balance")))
    reference = clean_reference(_cell_at(raw_row, mapping.get("reference")))
    _, fx_rate = extract_exchange_rate(description)
    extracted_party, sanitized = build_clean_description(
        description,
        own_company=own_company,
        direction=direction,
    )
    counterparty = explicit_counterparty or extracted_party
    fx_details = extract_fx_exchange_details(description)
    tl_amount: Decimal | None = None
    is_fx_deal = fx_details is not None
    if fx_details is not None:
        if fx_details["tl_amount"] is not None:
            tl_amount = fx_details["tl_amount"]
        if fx_details["exchange_rate"] is not None:
            fx_rate = fx_details["exchange_rate"]

    return (
        StatementRow(
            row_index=row_num,
            txn_date=txn_date,
            description=description,
            amount=amount if direction == "in" else -amount,
            direction=direction,  # type: ignore[arg-type]
            reference=reference,
            currency=currency,
            balance=balance,
            counterparty=counterparty,
            sanitized_description=sanitized,
            exchange_rate=fx_rate,
            source_file=source_name,
            tl_amount=tl_amount,
            is_fx_exchange=is_fx_deal,
            currency_explicit=currency_explicit,
        ),
        None,
    )


def _build_statement_row(
    raw_row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
    row_num: int,
    source_name: str,
    own_company: str,
) -> StatementRow | None:
    row, _ = _build_statement_row_with_reason(
        raw_row=raw_row,
        mapping=mapping,
        profile=profile,
        row_num=row_num,
        source_name=source_name,
        own_company=own_company,
    )
    return row


def apply_bank_currency_fallback(
    rows: list[StatementRow],
    bank_currency: str,
) -> tuple[list[StatementRow], int]:
    """Dövizli 102 hesabına bağlı satırlarda eksik/varsayılan TRY'yi mizan dövizine çeker."""
    updated: list[StatementRow] = []
    changed = 0
    for row in rows:
        if not row.currency_explicit and (row.currency or "TRY").upper() == "TRY":
            updated.append(replace(row, currency=bank_currency))
            changed += 1
        else:
            updated.append(row)
    return updated, changed


def _score_balance_orientation(
    bal_rows: Sequence[StatementRow],
    tolerance: Decimal,
) -> str:
    fwd_ok = 0
    rev_ok = 0
    for prev_row, cur_row in zip(bal_rows, bal_rows[1:], strict=False):
        assert prev_row.balance is not None and cur_row.balance is not None
        if abs((prev_row.balance + cur_row.amount) - cur_row.balance) <= tolerance:
            fwd_ok += 1
        if abs((cur_row.balance + prev_row.amount) - prev_row.balance) <= tolerance:
            rev_ok += 1
    return "reverse" if rev_ok > fwd_ok else "forward"


def _collect_balance_breaks(
    ordered: Sequence[StatementRow],
    tolerance: Decimal,
) -> list[str]:
    warnings: list[str] = []
    for prev_row, cur_row in zip(ordered, ordered[1:], strict=False):
        assert prev_row.balance is not None and cur_row.balance is not None
        expected = prev_row.balance + cur_row.amount
        delta = cur_row.balance - expected
        if abs(delta) > tolerance:
            warnings.append(
                f"Bakiye süreklilik uyarısı (satır {cur_row.row_index}): "
                f"beklenen={expected:.2f}, gerçekleşen={cur_row.balance:.2f}, fark={delta:.2f}"
            )
    return warnings


def check_running_balance_continuity(
    rows: Sequence[StatementRow],
    *,
    tolerance: Decimal = Decimal("0.01"),
) -> list[str]:
    """Ekstre `Bakiye` sütununu ileri/geri yönlü kontrol edip kopuş uyarıları döndürür."""
    bal_rows = [row for row in rows if row.balance is not None]
    if len(bal_rows) < 2:
        return []
    orientation = _score_balance_orientation(bal_rows, tolerance)
    ordered = list(reversed(bal_rows)) if orientation == "reverse" else bal_rows
    warnings = _collect_balance_breaks(ordered, tolerance)
    opening = ordered[0].balance
    closing = ordered[-1].balance
    assert opening is not None and closing is not None
    net_after_opening = sum((row.amount for row in ordered[1:]), Decimal("0.00"))
    expected_closing = opening + net_after_opening
    net_delta = closing - expected_closing
    if abs(net_delta) > tolerance:
        warnings.append(
            f"Net bakiye tutarsızlığı ({orientation}): açılış={opening:.2f}, "
            f"net={net_after_opening:.2f}, beklenen kapanış={expected_closing:.2f}, "
            f"gerçekleşen kapanış={closing:.2f}, fark={net_delta:.2f}"
        )
    return warnings
