"""Sentetik ve anonimleştirilmiş golden test veri üreticileri (sıfır ikili fixture)."""

from __future__ import annotations

import json
from pathlib import Path

from openpyxl import Workbook

from bank2luca.workspace import atomic_write_text

SYNTHETIC_COMPANY = "ORNEK TICARET A.S."
TRY_IBAN = "TR000000000000000000900001"
EUR_IBAN = "TR000000000000000000900002"
TRY_ACC_NO = "900001"
EUR_ACC_NO = "900002"


def build_synthetic_mizan(path: Path) -> Path:
    """102.01 (TRY), 102.02 (EUR), 120.01, 320.01/02, 431.01 ve 770.01 içeren Mizan üretir."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Mizan"
    ws.append([SYNTHETIC_COMPANY, "", "", ""])
    ws.append(["Hesap Kodu", "Hesap Adı", "Borç", "Alacak"])
    rows = [
        ("102.01.001", f"GARANTI TRY HESAP {TRY_ACC_NO} {TRY_IBAN}", 10000.0, 0.0),
        ("102.02.001", f"ISBANK EUR HESAP {EUR_ACC_NO} {EUR_IBAN}", 1000.0, 0.0),
        ("108.01.001", "POS ALACAKLARI", 0.0, 0.0),
        ("120.01.001", "BETA PAZARLAMA LTD STI", 5000.0, 0.0),
        ("320.01.001", "ALFA TEDARIK A.S.", 0.0, 3000.0),
        ("320.02.001", "ALFA EUR TEDARIK LTD EUR", 0.0, 500.0),
        ("431.01.001", "ORTAK MEHMET KAYA", 0.0, 2000.0),
        ("770.01.001", "BANKA MASRAF VE KOMISYON GIDERI", 250.0, 0.0),
    ]
    for item in rows:
        ws.append(list(item))
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def seed_tcmb_cache(workspace: Path) -> Path:
    """Deterministik EUR/USD kurlarıyla `data/tcmb_rates_cache.json` oluşturur."""
    cache_path = workspace / "data" / "tcmb_rates_cache.json"
    payload = {
        "version": 1,
        "bulletins": {
            "2026-12-01": {"EUR": "36.50000000", "USD": "34.12500000"},
            "2026-12-02": {"EUR": "36.50000000", "USD": "34.12500000"},
            "2026-12-03": {"EUR": "36.50000000", "USD": "34.12500000"},
        },
        "date_map": {
            "prev-business-day:2026-12-02": "2026-12-01",
            "prev-business-day:2026-12-03": "2026-12-02",
            "prev-business-day:2026-12-04": "2026-12-03",
        },
    }
    atomic_write_text(cache_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return cache_path


def build_try_xlsx_statement(path: Path) -> Path:
    """Giriş, çıkış, ortak 431 ve net-sıfır ters işlem çifti içeren TRY XLSX ekstresi."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Hareketler"
    ws.append(["Unvan", SYNTHETIC_COMPANY, "", "", ""])
    ws.append(["Hesap No", TRY_ACC_NO, TRY_IBAN, "", ""])
    ws.append(["Tarih", "Açıklama", "Tutar", "Dekont No", "Bakiye"])
    txns = [
        ("02.12.2026", "BETA PAZARLAMA LTD STI fatura tahsilat", 5000.0, "G001", 15000.0),
        ("02.12.2026", "ORTAK MEHMET KAYA ödeme", -2000.0, "G002", 13000.0),
        ("03.12.2026", "EFT işlem ücreti BSMV", -125.0, "G003", 12875.0),
        ("03.12.2026", "ALFA TEDARIK A.S. ödeme", -400.0, "G004", 12475.0),
        ("03.12.2026", "TERS İŞLEM - ALFA TEDARIK A.S. ödeme", 400.0, "G005", 12875.0),
    ]
    for item in txns:
        ws.append(list(item))
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def build_fx_eur_xlsx_statement(path: Path) -> Path:
    """`102.02.001` (EUR) ile eşleşen açık para birimli EUR XLSX ekstresi."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Hareketler"
    ws.append(["Unvan", SYNTHETIC_COMPANY, "", "", "", ""])
    ws.append(["Hesap No", EUR_ACC_NO, EUR_IBAN, "", "", ""])
    ws.append(["Tarih", "Açıklama", "Tutar", "Para Birimi", "Dekont No", "Bakiye"])
    txns = [
        ("02.12.2026", "ALFA EUR TEDARIK LTD ödeme", -100.0, "EUR", "E001", 900.0),
        ("03.12.2026", "BANKA MASRAF EUR", -10.0, "EUR", "E002", 890.0),
    ]
    for item in txns:
        ws.append(list(item))
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def build_try_cp1254_csv_statement(path: Path) -> Path:
    """Başı boş satırlı, Türkçe karakterli ve çok satırlı tırnaklı `cp1254` CSV ekstresi."""
    content = (
        "\n"
        f"Unvan;{SYNTHETIC_COMPANY};;;\n"
        f"Hesap No;{TRY_ACC_NO};{TRY_IBAN};;\n"
        "Tarih;Açıklama;Tutar;Referans;Bakiye\n"
        '02.12.2026;"BETA PAZARLAMA ŞĞİÖÜÇ\n'
        'Çok satırlı tahsilat";1.500,00;C001;11.500,00\n'
        "03.12.2026;EFT masraf ücreti;-25,50;C002;11.474,50\n"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content.encode("cp1254"))
    return path


def _escape_pdf_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _build_pdf_content_stream(lines: list[tuple[float, float, str]]) -> bytes:
    ops = ["BT", "/F1 9 Tf"]
    for x_pos, y_pos, text in lines:
        ops.append(f"1 0 0 1 {x_pos:.1f} {y_pos:.1f} Tm ({_escape_pdf_text(text)}) Tj")
    ops.append("ET")
    return ("\n".join(ops) + "\n").encode("latin-1", errors="replace")


def _assemble_pdf_document(objects: list[bytes]) -> bytes:
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for idx, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        out.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    out.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    return bytes(out)


def write_minimal_multipage_pdf(path: Path, pages: list[list[tuple[float, float, str]]]) -> Path:
    """Saf Python ile `pdfplumber`-okunabilir çok sayfalı minimal PDF 1.4 dosyası yazar."""
    objects: list[bytes] = [b"", b"", b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    page_ids: list[int] = []
    for page_lines in pages:
        stream_bytes = _build_pdf_content_stream(page_lines)
        content_obj = (
            f"<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream"
        )
        content_id = len(objects) + 1
        objects.append(content_obj)
        page_id = len(objects) + 1
        page_ids.append(page_id)
        objects.append(
            (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>"
            ).encode("ascii")
        )
    kids = " ".join(f"{pid} 0 R" for pid in page_ids)
    objects[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objects[1] = f"<< /Type /Pages /Kids [{kids}] /Count {len(page_ids)} >>".encode("ascii")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_assemble_pdf_document(objects))
    return path


def build_try_multipage_pdf_statement(path: Path) -> Path:
    """Sayfa 1'de `100,00 USD satis` geçen 2 sayfalı sentetik TRY banka ekstresi PDF'i."""
    page1: list[tuple[float, float, str]] = [
        (40, 750, f"Sayin: {SYNTHETIC_COMPANY}"),
        (40, 735, f"Hesap No: {TRY_ACC_NO}  {TRY_IBAN}"),
        (40, 720, "Para Birimi: TRY"),
        (40, 705, "Donem Basi Bakiye: 10.000,00"),
        (40, 675, "Tarih"),
        (120, 675, "Aciklama"),
        (360, 675, "Tutar"),
        (460, 675, "Bakiye"),
        (40, 650, "02.12.2026"),
        (120, 650, "100,00 USD satis tahsilat"),
        (360, 650, "3.650,00"),
        (460, 650, "13.650,00"),
        (40, 630, "02.12.2026"),
        (120, 630, "ALFA TEDARIK odeme"),
        (360, 630, "-1.000,00"),
        (460, 630, "12.650,00"),
    ]
    page2: list[tuple[float, float, str]] = [
        (40, 720, "Tarih"),
        (120, 720, "Aciklama"),
        (360, 720, "Tutar"),
        (460, 720, "Bakiye"),
        (40, 695, "03.12.2026"),
        (120, 695, "BETA PAZARLAMA tahsilat"),
        (360, 695, "2.350,00"),
        (460, 695, "15.000,00"),
    ]
    return write_minimal_multipage_pdf(path, [page1, page2])


def build_try_420_rows_multisheet_statement(path: Path) -> Path:
    """400. satır sınırına 3 satırlık AKPOS fişi yerleştiren ~421 satırlık TRY XLSX ekstresi."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Hareketler"
    ws.append(["Unvan", SYNTHETIC_COMPANY, "", "", ""])
    ws.append(["Hesap No", TRY_ACC_NO, TRY_IBAN, "", ""])
    ws.append(["Tarih", "Açıklama", "Tutar", "Dekont No", "Bakiye"])
    balance = 10000.0
    # 199 normal 2-line vouchers -> 398 data rows on Luca_Fis_01
    for i in range(1, 200):
        amt = float(100 + i)
        balance += amt
        ws.append(["02.12.2026", f"BETA PAZARLAMA tahsilat {i:03d}", amt, f"M{i:03d}", balance])
    # Voucher 200: 3-line AKPOS voucher right at row 399..401 (must move whole to Luca_Fis_02)
    akpos_amt = 500.0
    balance += akpos_amt
    ws.append(["02.12.2026", "AKPOS tahsilat KS:2.50TL", akpos_amt, "M200", balance])
    # 10 more normal 2-line vouchers -> 20 data rows (total: 398 + 3 + 20 = 421 data rows)
    for i in range(201, 211):
        amt = 50.0
        balance -= amt
        ws.append(["03.12.2026", f"ALFA TEDARIK odeme {i:03d}", -amt, f"M{i:03d}", balance])
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path
