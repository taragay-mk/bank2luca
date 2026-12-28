"""Luca MMP 14 sütunlu (A:N) MF fiş çıktısı ve `Inceleme_Raporu` yazıcı."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from bank2luca.models import (
    UNMATCHED_FALLBACK_CODE,
    MatchDecision,
    StatementRow,
    VoucherLine,
)
from bank2luca.sanitizer import format_standardized_description
from bank2luca.tabular import fold_turkish, quantize_money, safe_cell
from bank2luca.text_safety import clean_doc_no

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
EIGHT_DP = Decimal("0.00000001")
FX_EXCHANGE_MARKERS = (
    "doviz alis",
    "doviz satis",
    "doviz alim",
    "doviz satim",
    "doviz bozum",
    "kur bozum",
    "fx buy",
    "fx sell",
)

HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
HEADER_FONT = Font(color="FFFFFF", bold=True)
WARN_FILL = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")


def quantize_rate(value: Decimal) -> Decimal:
    """Döviz kurunu 8 ondalık haneye (`ROUND_HALF_UP`) yuvarlar."""
    return value.quantize(EIGHT_DP, rounding=ROUND_HALF_UP)


def is_fx_exchange_row(row: StatementRow) -> bool:
    """Satırın döviz alım/satım işlemi olup olmadığını belirler."""
    if row.is_fx_exchange:
        return True
    folded = fold_turkish(f"{row.sanitized_description} {row.description}")
    return any(marker in folded for marker in FX_EXCHANGE_MARKERS)


def _resolve_tl_and_fx_amounts(
    row: StatementRow,
    amount: Decimal,
) -> tuple[Decimal, Decimal | None, Decimal | None, bool]:
    """`(tl_tutar, kur, doviz_tutar, doviz_alim_satim_mi)` dörtlüsünü hesaplar."""
    currency = (row.currency or "TRY").upper()
    if currency == "TRY":
        return amount, row.exchange_rate, None, False
    fx_exchange = is_fx_exchange_row(row)
    if fx_exchange and row.tl_amount is not None and row.tl_amount > 0:
        tl_amount = quantize_money(row.tl_amount)
        if row.exchange_rate is not None and row.exchange_rate > 0:
            rate = quantize_rate(row.exchange_rate)
        else:
            rate = quantize_rate(tl_amount / amount)
        return tl_amount, rate, amount, True
    fx_rate = row.exchange_rate
    if fx_rate is not None and fx_rate > 0:
        return quantize_money(amount * fx_rate), fx_rate, amount, fx_exchange
    return Decimal("0.00"), None, amount, fx_exchange


def validate_voucher_balance(lines: Sequence[VoucherLine]) -> None:
    """Her fişin toplam Borç == toplam Alacak dengesini `Decimal` bazında doğrular."""
    totals: dict[str, list[Decimal]] = {}
    for line in lines:
        bucket = totals.setdefault(line.voucher_no, [Decimal("0.00"), Decimal("0.00")])
        bucket[0] += quantize_money(line.debit)
        bucket[1] += quantize_money(line.credit)
    for voucher_no, (total_debit, total_credit) in totals.items():
        if total_debit != total_credit:
            raise ValueError(
                f"Fiş dengesiz ({voucher_no}): Borç={total_debit} != Alacak={total_credit}"
            )


def _build_akpos_lines(
    row: StatementRow,
    *,
    clean_bank_code: str,
    counter_code: str,
    raw_amount: Decimal,
    voucher_no: str,
    voucher_description: str,
    doc_no: str,
    detail: str,
    comm_detail: str,
    document_type: str,
) -> list[VoucherLine]:
    if (row.currency or "TRY").upper() != "TRY":
        raise ValueError("AKPOS komisyon ayrıştırması yalnızca TRY satırlarında desteklenir.")
    if row.commission_amount is None:
        raise ValueError("AKPOS komisyon tutarı (commission_amount) eksik.")
    ks_amount = quantize_money(row.commission_amount)
    gross_amount = raw_amount + ks_amount
    comm_code = row.commission_account_code.strip() or UNMATCHED_FALLBACK_CODE
    currency = row.currency or "TRY"
    common = {
        "currency": currency,
        "exchange_rate": row.exchange_rate,
        "fx_amount": None,
        "voucher_no": voucher_no,
        "voucher_date": row.txn_date,
        "voucher_description": voucher_description,
        "document_no": doc_no,
        "document_date": row.txn_date,
        "document_type": document_type,
    }
    return [
        VoucherLine(
            account_code=clean_bank_code,
            debit=raw_amount,
            credit=Decimal("0.00"),
            line_description=detail,
            **common,
        ),
        VoucherLine(
            account_code=comm_code,
            debit=ks_amount,
            credit=Decimal("0.00"),
            line_description=comm_detail,
            **common,
        ),
        VoucherLine(
            account_code=counter_code,
            debit=Decimal("0.00"),
            credit=gross_amount,
            line_description=detail,
            **common,
        ),
    ]


def _build_deterministic_voucher_no(
    *,
    voucher_prefix: str,
    bank_account_code: str,
    row: StatementRow,
    amount: Decimal,
    seen_counts: dict[str, int],
) -> str:
    norm_desc = " ".join(fold_turkish(row.sanitized_description or row.description).split())
    payload = "|".join(
        (
            bank_account_code,
            row.txn_date.isoformat(),
            row.direction,
            str(amount),
            row.reference.strip(),
            norm_desc,
        )
    )
    short_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:6]
    base = f"{voucher_prefix}-{row.txn_date.strftime('%Y%m%d')}-{short_hash}"
    count = seen_counts.get(base, 0) + 1
    seen_counts[base] = count
    return base if count == 1 else f"{base}-{count}"


def build_voucher_lines_with_stats(
    items: Sequence[tuple[StatementRow, MatchDecision]],
    bank_account_code: str,
    voucher_prefix: str = "BNK",
    voucher_description: str = "Banka Ekstre Aktarımı",
    document_type: str = DEFAULT_DOCUMENT_TYPE,
    own_company_name: str = "",
) -> tuple[list[VoucherLine], int]:
    """Dengeli MF satırları ile sıfır tutarlı olduğu için atlanan satır sayısını döndürür."""
    clean_bank_code = bank_account_code.strip()
    if not clean_bank_code:
        raise ValueError("bank_account_code boş olamaz.")

    lines: list[VoucherLine] = []
    skipped_zero = 0
    seen_vouchers: dict[str, int] = {}
    for idx, (row, decision) in enumerate(items, start=1):
        raw_amount = quantize_money(row.abs_amount)
        if raw_amount == Decimal("0.00"):
            skipped_zero += 1
            continue
        tl_amount, fx_rate, fx_amount, is_fx_swap = _resolve_tl_and_fx_amounts(row, raw_amount)
        counter_code = decision.account_code.strip() or UNMATCHED_FALLBACK_CODE
        voucher_no = _build_deterministic_voucher_no(
            voucher_prefix=voucher_prefix,
            bank_account_code=clean_bank_code,
            row=row,
            amount=raw_amount,
            seen_counts=seen_vouchers,
        )
        doc_no = clean_doc_no(row.reference) or f"{idx:04d}"
        detail = format_standardized_description(
            row.description,
            sanitized_description=row.sanitized_description,
            counterparty=row.counterparty,
            direction=row.direction,
            rule_id=decision.rule_id,
            own_company_name=own_company_name,
        )

        if (
            row.direction == "in"
            and row.commission_amount is not None
            and row.commission_amount > 0
        ):
            comm_detail = format_standardized_description(
                row.description,
                sanitized_description=row.sanitized_description,
                counterparty=row.counterparty,
                direction=row.direction,
                rule_id=decision.rule_id,
                own_company_name=own_company_name,
                suffix="(POS Komisyon)",
            )
            lines.extend(
                _build_akpos_lines(
                    row,
                    clean_bank_code=clean_bank_code,
                    counter_code=counter_code,
                    raw_amount=raw_amount,
                    voucher_no=voucher_no,
                    voucher_description=voucher_description,
                    doc_no=doc_no,
                    detail=detail,
                    comm_detail=comm_detail,
                    document_type=document_type,
                )
            )
            continue

        if row.direction == "in":
            bank_debit, bank_credit = tl_amount, Decimal("0.00")
            counter_debit, counter_credit = Decimal("0.00"), tl_amount
        else:
            bank_debit, bank_credit = Decimal("0.00"), tl_amount
            counter_debit, counter_credit = tl_amount, Decimal("0.00")

        common = {
            "voucher_no": voucher_no,
            "voucher_date": row.txn_date,
            "voucher_description": voucher_description,
            "document_no": doc_no,
            "document_date": row.txn_date,
            "line_description": detail,
            "document_type": document_type,
        }
        fx_currency = row.currency or "TRY"
        counter_currency = None if (is_fx_swap and fx_currency != "TRY") else fx_currency
        counter_rate = None if (is_fx_swap and fx_currency != "TRY") else fx_rate
        counter_fx_amount = None if (is_fx_swap and fx_currency != "TRY") else fx_amount
        lines.append(
            VoucherLine(
                account_code=clean_bank_code,
                debit=bank_debit,
                credit=bank_credit,
                currency=fx_currency,
                exchange_rate=fx_rate,
                fx_amount=fx_amount,
                **common,
            )
        )
        lines.append(
            VoucherLine(
                account_code=counter_code,
                debit=counter_debit,
                credit=counter_credit,
                currency=counter_currency,
                exchange_rate=counter_rate,
                fx_amount=counter_fx_amount,
                **common,
            )
        )
    return lines, skipped_zero


def build_voucher_lines(
    items: Sequence[tuple[StatementRow, MatchDecision]],
    bank_account_code: str,
    voucher_prefix: str = "BNK",
    voucher_description: str = "Banka Ekstre Aktarımı",
    document_type: str = DEFAULT_DOCUMENT_TYPE,
    own_company_name: str = "",
) -> list[VoucherLine]:
    """Banka hareketleri ve kararlarından dengeli MF çift satırlarını üretir."""
    lines, _ = build_voucher_lines_with_stats(
        items,
        bank_account_code=bank_account_code,
        voucher_prefix=voucher_prefix,
        voucher_description=voucher_description,
        document_type=document_type,
        own_company_name=own_company_name,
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
    validate_voucher_balance(lines)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    chunks = chunk_voucher_lines(lines, max_rows=max_rows_per_sheet)
    wb = Workbook()
    default_ws = wb.active

    if not chunks:
        ws = default_ws
        if ws is None:
            raise ValueError("Çalışma kitabı aktif sayfası oluşturulamadı.")
        ws.title = "Luca_Fis_01"
        ws.append(list(LUCA_HEADERS))
        _style_header(ws)
        _autofit_columns(ws)
        wb.save(output_path)
        return output_path, 0

    for chunk_idx, chunk in enumerate(chunks, start=1):
        ws = default_ws if chunk_idx == 1 else wb.create_sheet()
        if ws is None:
            raise ValueError("Çalışma kitabı sayfası oluşturulamadı.")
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
    if ws is None:
        raise ValueError("İnceleme raporu aktif sayfası oluşturulamadı.")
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
