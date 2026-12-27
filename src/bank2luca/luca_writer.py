"""Luca MMP 14 sütunlu (A:N) MF fiş çıktısı ve `Inceleme_Raporu` yazıcı."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from bank2luca.models import MatchDecision, StatementRow, VoucherLine
from bank2luca.tabular import safe_cell

LUCA_HEADERS: tuple[str, ...] = (
    "Fiş No",
    "Fiş Tarihi",
    "Fiş Açıklama",
    "Hesap Kodu",
    "Evrak No",
    "Evrak Tarihi",
    "Detay Açıklama",
    "Borç",
    "Alacak",
    "Miktar",
    "Belge Türü",
    "Para Birimi",
    "Kur",
    "Döviz Tutar",
)

REVIEW_HEADERS: tuple[str, ...] = (
    "Satır",
    "Tarih",
    "Yön",
    "Tutar",
    "Para Birimi",
    "Evrak No",
    "Açıklama (Temiz)",
    "Önerilen Hesap Kodu",
    "Hesap Adı",
    "Kaynak",
    "Güven",
    "İnceleme Gerekli",
    "Gerekçe",
)

MAX_ROWS_PER_SHEET = 400
DEFAULT_DOCUMENT_TYPE = "MF"
TWO_DP = Decimal("0.01")

HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True)
WARN_FILL = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")


def quantize_money(value: Decimal) -> Decimal:
    """Tutarı 2 ondalık haneye yuvarlar."""
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


def build_voucher_lines(
    items: Sequence[tuple[StatementRow, MatchDecision]],
    bank_account_code: str,
    voucher_prefix: str = "BNK",
    voucher_description: str = "Banka Ekstre Aktarımı",
    document_type: str = DEFAULT_DOCUMENT_TYPE,
) -> list[VoucherLine]:
    """Banka hareketleri ve kararlarından dengeli MF çift satırlarını üretir."""
    clean_bank_code = bank_account_code.strip()
    if not clean_bank_code:
        raise ValueError("bank_account_code boş olamaz.")

    lines: list[VoucherLine] = []
    for idx, (row, decision) in enumerate(items, start=1):
        amount = quantize_money(row.abs_amount)
        if amount == Decimal("0.00"):
            continue
        counter_code = decision.account_code.strip() or "999.99.999"
        voucher_no = f"{voucher_prefix}-{row.txn_date.strftime('%Y%m%d')}-{idx:04d}"
        doc_no = row.reference or f"{idx:04d}"
        detail = row.sanitized_description or row.description
        fx_rate = row.exchange_rate
        fx_amount = amount if row.currency != "TRY" else None

        if row.direction == "in":
            bank_debit, bank_credit = amount, Decimal("0.00")
            counter_debit, counter_credit = Decimal("0.00"), amount
        else:
            bank_debit, bank_credit = Decimal("0.00"), amount
            counter_debit, counter_credit = amount, Decimal("0.00")

        common = {
            "voucher_no": voucher_no,
            "voucher_date": row.txn_date,
            "voucher_description": voucher_description,
            "document_no": doc_no,
            "document_date": row.txn_date,
            "line_description": detail,
            "document_type": document_type,
            "currency": row.currency or "TRY",
            "exchange_rate": fx_rate,
            "fx_amount": fx_amount,
        }
        lines.append(
            VoucherLine(
                account_code=clean_bank_code,
                debit=bank_debit,
                credit=bank_credit,
                **common,
            )
        )
        lines.append(
            VoucherLine(
                account_code=counter_code,
                debit=counter_debit,
                credit=counter_credit,
                **common,
            )
        )
    return lines


def chunk_voucher_lines(
    lines: Sequence[VoucherLine],
    max_rows: int = MAX_ROWS_PER_SHEET,
) -> list[list[VoucherLine]]:
    """Satırları fiş bütünlüğünü bozmadan `max_rows` (varsayılan 400) sınırıyla böler."""
    if max_rows < 2:
        raise ValueError("max_rows en az 2 olmalıdır.")
    if not lines:
        return []

    groups: list[list[VoucherLine]] = []
    current_no = lines[0].voucher_no
    current_group: list[VoucherLine] = []
    for line in lines:
        if line.voucher_no != current_no:
            groups.append(current_group)
            current_no = line.voucher_no
            current_group = [line]
        else:
            current_group.append(line)
    groups.append(current_group)

    chunks: list[list[VoucherLine]] = []
    bucket: list[VoucherLine] = []
    for group in groups:
        if bucket and len(bucket) + len(group) > max_rows:
            chunks.append(bucket)
            bucket = []
        bucket.extend(group)
    if bucket:
        chunks.append(bucket)
    return chunks


def _style_header(ws) -> None:
    for col_idx in range(1, ws.max_column + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"


def _autofit_columns(ws, max_width: int = 52) -> None:
    for col_idx in range(1, ws.max_column + 1):
        letter = get_column_letter(col_idx)
        best = 10
        for row_idx in range(1, ws.max_row + 1):
            value = ws.cell(row=row_idx, column=col_idx).value
            if value is not None:
                best = max(best, min(max_width, len(str(value)) + 2))
        ws.column_dimensions[letter].width = best


def write_luca_workbook(
    lines: Sequence[VoucherLine],
    output_path: Path,
    max_rows_per_sheet: int = MAX_ROWS_PER_SHEET,
) -> tuple[Path, int]:
    """Luca 14 sütun (A:N), MF belge türlü ve sayfa başı en fazla 400 satırlı XLSX yazar."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    chunks = chunk_voucher_lines(lines, max_rows=max_rows_per_sheet)
    wb = Workbook()
    default_ws = wb.active

    if not chunks:
        ws = default_ws
        assert ws is not None
        ws.title = "Luca_Fis_01"
        ws.append(list(LUCA_HEADERS))
        _style_header(ws)
        _autofit_columns(ws)
        wb.save(output_path)
        return output_path, 0

    for chunk_idx, chunk in enumerate(chunks, start=1):
        ws = default_ws if chunk_idx == 1 else wb.create_sheet()
        assert ws is not None
        ws.title = f"Luca_Fis_{chunk_idx:02d}"
        ws.append(list(LUCA_HEADERS))
        for line in chunk:
            ws.append(
                [
                    safe_cell(line.voucher_no),
                    line.voucher_date.strftime("%d.%m.%Y"),
                    safe_cell(line.voucher_description),
                    safe_cell(line.account_code),
                    safe_cell(line.document_no),
                    line.document_date.strftime("%d.%m.%Y"),
                    safe_cell(line.line_description),
                    float(line.debit) if line.debit else 0.0,
                    float(line.credit) if line.credit else 0.0,
                    float(line.quantity) if line.quantity is not None else None,
                    safe_cell(line.document_type),
                    safe_cell(line.currency),
                    float(line.exchange_rate) if line.exchange_rate is not None else None,
                    float(line.fx_amount) if line.fx_amount is not None else None,
                ]
            )
        _style_header(ws)
        _apply_luca_number_formats(ws)
        _autofit_columns(ws)

    wb.save(output_path)
    return output_path, len(chunks)


def _apply_luca_number_formats(ws) -> None:
    for row_idx in range(2, ws.max_row + 1):
        ws.cell(row=row_idx, column=8).number_format = "#,##0.00"
        ws.cell(row=row_idx, column=9).number_format = "#,##0.00"
        if ws.cell(row=row_idx, column=13).value is not None:
            ws.cell(row=row_idx, column=13).number_format = "#,##0.0000"
        if ws.cell(row=row_idx, column=14).value is not None:
            ws.cell(row=row_idx, column=14).number_format = "#,##0.00"


def write_review_report(
    items: Sequence[tuple[StatementRow, MatchDecision]],
    output_path: Path,
    statement_name: str,
    bank_account_code: str,
    total_in: Decimal,
    total_out: Decimal,
) -> Path:
    """`Inceleme_Raporu` ve `Ozet` sayfalarını içeren inceleme XLSX raporunu yazar."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Inceleme_Raporu"
    ws.append(list(REVIEW_HEADERS))

    for row, decision in items:
        direction_tr = "GİRİŞ" if row.direction == "in" else "ÇIKIŞ"
        review_flag = (
            "EVET" if decision.review_required or decision.source == "unmatched" else "HAYIR"
        )
        ws.append(
            [
                row.row_index,
                row.txn_date.strftime("%d.%m.%Y"),
                direction_tr,
                float(quantize_money(row.abs_amount)),
                safe_cell(row.currency),
                safe_cell(row.reference),
                safe_cell(row.sanitized_description or row.description),
                safe_cell(decision.account_code),
                safe_cell(decision.account_name),
                safe_cell(decision.source),
                decision.confidence,
                review_flag,
                safe_cell(decision.reason),
            ]
        )
        if review_flag == "EVET":
            current_row = ws.max_row
            for col_idx in range(1, len(REVIEW_HEADERS) + 1):
                ws.cell(row=current_row, column=col_idx).fill = WARN_FILL

    _style_header(ws)
    for row_idx in range(2, ws.max_row + 1):
        ws.cell(row=row_idx, column=4).number_format = "#,##0.00"
        ws.cell(row=row_idx, column=11).number_format = "0.00"
    _autofit_columns(ws)

    _add_summary_sheet(
        wb=wb,
        items=items,
        statement_name=statement_name,
        bank_account_code=bank_account_code,
        total_in=total_in,
        total_out=total_out,
    )
    wb.save(output_path)
    return output_path


def _add_summary_sheet(
    wb: Workbook,
    items: Sequence[tuple[StatementRow, MatchDecision]],
    statement_name: str,
    bank_account_code: str,
    total_in: Decimal,
    total_out: Decimal,
) -> None:
    summary_ws = wb.create_sheet(title="Ozet")
    summary_ws.append(["Metrik", "Değer"])
    unmatched = sum(1 for _, dec in items if dec.source == "unmatched")
    review_count = sum(1 for _, dec in items if dec.review_required or dec.source == "unmatched")
    rows = [
        ("Kaynak Ekstre", safe_cell(statement_name)),
        ("Banka Hesap Kodu", safe_cell(bank_account_code)),
        ("Toplam Hareket", len(items)),
        ("Eşleşen", len(items) - unmatched),
        ("Eşleşmeyen", unmatched),
        ("İnceleme Gerekli", review_count),
        ("Toplam Giriş", float(quantize_money(total_in))),
        ("Toplam Çıkış", float(quantize_money(total_out))),
        ("Net Hareket", float(quantize_money(total_in - total_out))),
    ]
    for label, value in rows:
        summary_ws.append([label, value])
    _style_header(summary_ws)
    for row_idx in (8, 9, 10):
        summary_ws.cell(row=row_idx, column=2).number_format = "#,##0.00"
    _autofit_columns(summary_ws)
