"""tabular.py ve sanitizer.py birim testleri."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook

from bank2luca.sanitizer import extract_exchange_rate, normalize_matching_key, sanitize_description
from bank2luca.tabular import (
    clean_reference,
    format_turkish_decimal,
    parse_date,
    parse_turkish_decimal,
    read_csv_rows,
    read_xlsx_rows,
    safe_cell,
)


def test_parse_date_variants() -> None:
    assert parse_date("15.12.2026") == date(2026, 12, 15)
    assert parse_date("15/12/2026 14:30") == date(2026, 12, 15)
    assert parse_date("2026-12-15T09:00:00") == date(2026, 12, 15)
    assert parse_date("geçersiz") is None


def test_parse_and_format_turkish_decimal() -> None:
    assert parse_turkish_decimal("1.234,56") == Decimal("1234.56")
    assert parse_turkish_decimal("-850,00 TL") == Decimal("-850.00")
    assert parse_turkish_decimal("(42,50)") == Decimal("-42.50")
    assert parse_turkish_decimal("1234.56") == Decimal("1234.56")
    assert parse_turkish_decimal("1.250") == Decimal("1250")
    assert format_turkish_decimal(Decimal("12345.6")) == "12.345,60"


def test_safe_cell_prevents_formula_injection() -> None:
    assert safe_cell("=SUM(A1:A2)") == "'=SUM(A1:A2)"
    assert safe_cell("+100") == "'+100"
    assert safe_cell("-50") == "'-50"
    assert safe_cell("@cmd") == "'@cmd"
    assert safe_cell("Normal metin") == "Normal metin"
    assert safe_cell(123.45) == 123.45


def test_clean_reference() -> None:
    assert clean_reference(12345.0) == "12345"
    assert clean_reference("98765.0") == "98765"
    assert clean_reference("DEK-001") == "DEK-001"


def test_read_csv_utf8_sig_and_cp1254(tmp_path: Path) -> None:
    utf8_csv = tmp_path / "utf8.csv"
    utf8_csv.write_text(
        "Tarih;Açıklama;Tutar\n15.12.2026;Şirket Ödemesi;1.250,50\n", encoding="utf-8-sig"
    )
    rows_utf8 = read_csv_rows(utf8_csv)
    assert rows_utf8[0] == ["Tarih", "Açıklama", "Tutar"]
    assert rows_utf8[1][1] == "Şirket Ödemesi"

    cp_csv = tmp_path / "cp1254.csv"
    cp_csv.write_bytes("Tarih;Açıklama;Tutar\n15.12.2026;İade İşlemi;-500,00\n".encode("cp1254"))
    rows_cp = read_csv_rows(cp_csv)
    assert rows_cp[1][1] == "İade İşlemi"


def test_read_xlsx_rows(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "sample.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["Tarih", "Açıklama", "Borç", "Alacak"])
    ws.append(["15.12.2026", "POS Tahsilatı", 1000.0, 0.0])
    ws.append([None, None, None, None])
    wb.save(xlsx_path)

    rows = read_xlsx_rows(xlsx_path)
    assert len(rows) == 2
    assert rows[1][1] == "POS Tahsilatı"


def test_sanitizer_preserves_fx_rate_and_strips_sql_chars() -> None:
    raw = (
        "ACME TEKNOLOJİ ANONİM ŞİRKETİ 'test' ; % "
        "TR12 3456 7890 1234 5678 9012 34 "
        "çok uzun bir açıklama metni burada devam ediyor "
        "Döviz Satış Kur: 49,8219"
    )
    snippet, rate = extract_exchange_rate(raw)
    assert snippet == "Döviz Satış Kur: 49,8219"
    assert rate == Decimal("49.8219")

    cleaned = sanitize_description(raw, max_len=99)
    assert len(cleaned) <= 99
    assert "Döviz Satış Kur: 49,8219" in cleaned
    assert "'" not in cleaned
    assert ";" not in cleaned
    assert "%" not in cleaned
    assert "ACME TEKNOLOJİ" in cleaned
    assert "A.Ş." not in cleaned
    assert "TR12" not in cleaned


def test_normalize_matching_key_strips_long_numbers() -> None:
    k1 = normalize_matching_key("ACME LTD. ŞTİ. Fatura 2026123456 Ödemesi")
    k2 = normalize_matching_key("ACME LTD. ŞTİ. Fatura 2026999888 Ödemesi")
    assert k1 == k2
