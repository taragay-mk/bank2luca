"""Luca MMP 14 sütunlu (A:N) fiş çıktıları için salt-okunur doğrulayıcı."""

from __future__ import annotations

import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

from bank2luca.luca_writer import LUCA_HEADERS, MAX_ROWS_PER_SHEET, quantize_money
from bank2luca.models import UNMATCHED_FALLBACK_CODE
from bank2luca.tabular import parse_date, parse_turkish_decimal, read_xlsx_all_sheets
from bank2luca.text_safety import is_edefter_safe

_FORMULA_PREFIXES = ("=", "+", "-", "@")
_TEXT_SAFETY_COLS = ((2, "Fiş Açıklama"), (4, "Evrak No"), (6, "Detay Açıklama"))


@dataclass
class LucaVerificationReport:
    """Tek bir Luca fiş XLSX dosyası için doğrulama sonucu."""

    path: Path
    sheet_count: int = 0
    row_count: int = 0
    voucher_count: int = 0
    total_debit: Decimal = Decimal("0.00")
    total_credit: Decimal = Decimal("0.00")
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        """Hiç hata yoksa `True` döndürür."""
        return not self.errors


def _cell_str(row: list[Any], idx: int) -> str:
    if idx >= len(row) or row[idx] is None:
        return ""
    return str(row[idx]).strip()


def _cell_raw(row: list[Any], idx: int) -> Any:
    return row[idx] if idx < len(row) else None


def _check_row_text_safety(
    row: list[Any],
    sheet_name: str,
    excel_row: int,
    errors: list[str],
    warnings: list[str],
) -> None:
    for col_idx, label in _TEXT_SAFETY_COLS:
        val = _cell_raw(row, col_idx)
        if not isinstance(val, str) or not val:
            continue
        if val[0] in _FORMULA_PREFIXES:
            errors.append(
                f"{sheet_name} satır {excel_row}: {label} kaçışsız formül öneki içeriyor."
            )
        if not is_edefter_safe(val):
            warnings.append(
                f"{sheet_name} satır {excel_row}: {label} "
                "e-Defter/cp1254 uyumsuz karakter içeriyor."
            )


def _check_row_metadata(
    row: list[Any],
    sheet_name: str,
    excel_row: int,
    voucher_no: str,
    errors: list[str],
    warnings: list[str],
) -> None:
    if not voucher_no:
        errors.append(f"{sheet_name} satır {excel_row}: Fiş No boş.")
    voucher_date = parse_date(_cell_raw(row, 1))
    doc_date = parse_date(_cell_raw(row, 5))
    if voucher_date is None or doc_date is None:
        errors.append(f"{sheet_name} satır {excel_row}: Fiş/Evrak tarihi ayrıştırılamadı.")
    elif voucher_date != doc_date:
        errors.append(
            f"{sheet_name} satır {excel_row}: Fiş Tarihi ({voucher_date}) != "
            f"Evrak Tarihi ({doc_date})."
        )
    account_code = _cell_str(row, 3)
    if not account_code:
        errors.append(f"{sheet_name} satır {excel_row}: Hesap Kodu boş.")
    elif account_code == UNMATCHED_FALLBACK_CODE:
        warnings.append(
            f"{sheet_name} satır {excel_row}: Eşleşmeyen hesap kodu ({UNMATCHED_FALLBACK_CODE})."
        )
    doc_type = _cell_str(row, 10)
    if not doc_type:
        errors.append(f"{sheet_name} satır {excel_row}: Belge Türü boş.")
    elif doc_type != "MF":
        warnings.append(f"{sheet_name} satır {excel_row}: Beklenmeyen Belge Türü ({doc_type}).")


def _check_voucher_doc_nos(voucher_doc_nos: dict[str, set[str]], errors: list[str]) -> None:
    for voucher_no, doc_nos in voucher_doc_nos.items():
        if len(doc_nos) > 1:
            joined = ", ".join(sorted(d or "<boş>" for d in doc_nos))
            errors.append(f"Fiş içinde birden fazla Evrak No ({voucher_no}): {joined}")


def _validate_sheet(
    sheet_name: str,
    rows: list[list[Any]],
    max_rows_per_sheet: int,
    voucher_totals: dict[str, list[Decimal]],
    voucher_doc_nos: dict[str, set[str]],
    report: LucaVerificationReport,
) -> None:
    header = tuple(str(c).strip() if c is not None else "" for c in rows[0][: len(LUCA_HEADERS)])
    if len(rows[0]) != len(LUCA_HEADERS) or header != LUCA_HEADERS:
        report.errors.append(f"{sheet_name}: Başlık 14 sütunlu (A:N) Luca şemasıyla uyuşmuyor.")
        return
    data_rows = rows[1:]
    if len(data_rows) > max_rows_per_sheet:
        report.errors.append(
            f"{sheet_name}: Satır sayısı sınırı aşıyor ({len(data_rows)} > {max_rows_per_sheet})."
        )
    for offset, row in enumerate(data_rows, start=2):
        voucher_no = _cell_str(row, 0)
        _check_row_metadata(row, sheet_name, offset, voucher_no, report.errors, report.warnings)
        _check_row_text_safety(row, sheet_name, offset, report.errors, report.warnings)
        if voucher_no:
            voucher_doc_nos[voucher_no].add(_cell_str(row, 4))
        debit = parse_turkish_decimal(_cell_raw(row, 7))
        credit = parse_turkish_decimal(_cell_raw(row, 8))
        if debit is None or credit is None or debit < 0 or credit < 0:
            report.errors.append(f"{sheet_name} satır {offset}: Geçersiz Borç/Alacak tutarı.")
            continue
        debit_q = quantize_money(debit)
        credit_q = quantize_money(credit)
        bucket = voucher_totals[voucher_no]
        bucket[0] += debit_q
        bucket[1] += credit_q
        report.total_debit += debit_q
        report.total_credit += credit_q
        report.row_count += 1


def verify_luca_workbook(
    path: Path,
    *,
    max_rows_per_sheet: int = MAX_ROWS_PER_SHEET,
) -> LucaVerificationReport:
    """Luca 14 sütunlu (A:N) fiş XLSX dosyasını şema, denge ve güvenlik yönünden doğrular."""
    report = LucaVerificationReport(path=path)
    if not path.is_file():
        report.errors.append(f"Dosya bulunamadı: {path}")
        return report
    try:
        sheets = read_xlsx_all_sheets(path, data_only=False)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        report.errors.append(f"XLSX okunamadı: {exc}")
        return report
    if not sheets:
        report.errors.append("Çalışma kitabında dolu sayfa bulunamadı.")
        return report

    voucher_totals: dict[str, list[Decimal]] = defaultdict(
        lambda: [Decimal("0.00"), Decimal("0.00")]
    )
    voucher_doc_nos: dict[str, set[str]] = defaultdict(set)
    report.sheet_count = len(sheets)
    for sheet_name, rows in sheets:
        _validate_sheet(
            sheet_name,
            rows,
            max_rows_per_sheet,
            voucher_totals,
            voucher_doc_nos,
            report,
        )

    report.voucher_count = len(voucher_totals)
    for voucher_no, (debit_sum, credit_sum) in voucher_totals.items():
        if debit_sum != credit_sum:
            report.errors.append(
                f"Fiş dengesiz ({voucher_no}): Borç={debit_sum} != Alacak={credit_sum}"
            )
    _check_voucher_doc_nos(voucher_doc_nos, report.errors)
    return report
