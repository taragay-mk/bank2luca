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
    "parse_statement_file",
]


def _cell_at(row: Sequence[Any], idx: int | None) -> Any:
    if idx is None or idx >= len(row):
        return None
    return row[idx]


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


def _resolve_amount_and_direction(
    raw_row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
) -> tuple[Decimal, str] | None:
    if profile.mode == "split_columns":
        debit = parse_turkish_decimal(
            _cell_at(raw_row, mapping.get("debit")), Decimal("0.00")
        ) or Decimal("0.00")
        credit = parse_turkish_decimal(
            _cell_at(raw_row, mapping.get("credit")), Decimal("0.00")
        ) or Decimal("0.00")
        if debit > 0 and credit == 0:
            direction = "in" if profile.debit_is_inflow else "out"
            return debit, direction
        if credit > 0 and debit == 0:
            direction = "out" if profile.debit_is_inflow else "in"
            return credit, direction
        return None

    amount = parse_turkish_decimal(_cell_at(raw_row, mapping.get("amount")))
    if amount is None or amount == 0:
        return None
    ba_direction = _direction_from_ba_flag(_cell_at(raw_row, mapping.get("direction")))
    if ba_direction is not None:
        return abs(amount), ba_direction
    if amount > 0:
        return abs(amount), ("in" if profile.positive_is_inflow else "out")
    return abs(amount), ("out" if profile.positive_is_inflow else "in")


def parse_statement_file(path: Path, profile: ProfileConfig) -> list[StatementRow]:
    """Banka ekstresini profile göre normalize `StatementRow` listesine dönüştürür."""
    if path.suffix.lower() == ".pdf":
        return read_pdf_statement(path).rows
    raw_rows = read_tabular_rows(path, encoding=profile.encoding, delimiter=profile.delimiter)
    if profile.skip_rows > 0:
        raw_rows = raw_rows[profile.skip_rows :]
    if not raw_rows:
        return []

    required_groups: list[tuple[str, ...]] = [profile.columns.get("date", ("tarih",))]
    if profile.mode == "split_columns":
        required_groups.append(profile.columns.get("debit", ("borc",)))
        required_groups.append(profile.columns.get("credit", ("alacak",)))
    else:
        required_groups.append(profile.columns.get("amount", ("tutar",)))

    header_info = find_header_row(raw_rows, required_groups, min_matches=2)
    if header_info is None:
        return []
    header_idx, headers = header_info
    mapping = map_header_indices(headers, profile.columns)
    if "date" not in mapping:
        return []

    own_company = extract_own_company_name(raw_rows[:header_idx])
    parsed_rows: list[StatementRow] = []
    for row_num, raw_row in enumerate(raw_rows[header_idx + 1 :], start=1):
        parsed = _build_statement_row(
            raw_row=raw_row,
            mapping=mapping,
            profile=profile,
            row_num=row_num,
            source_name=path.name,
            own_company=own_company,
        )
        if parsed is not None:
            parsed_rows.append(parsed)
    return parsed_rows


def _build_statement_row(
    raw_row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
    row_num: int,
    source_name: str,
    own_company: str,
) -> StatementRow | None:
    txn_date = parse_date(_cell_at(raw_row, mapping.get("date")), formats=profile.date_formats)
    if txn_date is None:
        return None
    amt_dir = _resolve_amount_and_direction(raw_row, mapping, profile)
    if amt_dir is None:
        return None
    amount, direction = amt_dir
    raw_desc = _cell_at(raw_row, mapping.get("description"))
    description = str(raw_desc).strip() if raw_desc is not None else ""
    raw_counterparty = _cell_at(raw_row, mapping.get("counterparty"))
    explicit_counterparty = str(raw_counterparty).strip() if raw_counterparty is not None else ""
    if explicit_counterparty.isdigit():
        explicit_counterparty = ""
    raw_currency = _cell_at(raw_row, mapping.get("currency"))
    currency = (
        str(raw_currency).strip().upper()
        if raw_currency is not None and str(raw_currency).strip()
        else profile.default_currency
    )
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

    return StatementRow(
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
    )


def apply_bank_currency_fallback(
    rows: list[StatementRow],
    bank_currency: str,
) -> tuple[list[StatementRow], int]:
    """Dövizli 102 hesabına bağlı satırlarda eksik/varsayılan TRY'yi mizan dövizine çeker."""
    updated: list[StatementRow] = []
    changed = 0
    for row in rows:
        if (row.currency or "TRY").upper() == "TRY":
            updated.append(replace(row, currency=bank_currency))
            changed += 1
        else:
            updated.append(row)
    return updated, changed
