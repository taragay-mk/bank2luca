"""Tüm banka profilleri için %100 sentetik 2-3 satırlık okuma ve keşif testleri."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook

from bank2luca.assets import list_builtin_profiles
from bank2luca.auto_discover import detect_statement_profile, discover_workspace_files
from bank2luca.luca_writer import build_voucher_lines
from bank2luca.models import MatchDecision, StatementRow
from bank2luca.pipeline import parse_statement_file
from bank2luca.workspace import load_profile


def _assert_102_booking(rows: list[StatementRow]) -> None:
    """Satır 0 giriş (102 Borç), satır 1 çıkış (102 Alacak) muhasebe eşlemesini doğrular."""
    assert len(rows) == 2
    assert rows[0].direction == "in"
    assert rows[1].direction == "out"

    dummy = MatchDecision(account_code="320.01.001", source="rule", confidence=0.9, reason="test")
    lines = build_voucher_lines([(r, dummy) for r in rows], bank_account_code="102.01.001")
    assert len(lines) == 4

    in_bank, in_counter, out_bank, out_counter = lines
    assert in_bank.account_code == "102.01.001"
    assert in_bank.debit == rows[0].abs_amount
    assert in_bank.credit == Decimal("0.00")
    assert in_counter.debit == Decimal("0.00")
    assert in_counter.credit == rows[0].abs_amount

    assert out_bank.account_code == "102.01.001"
    assert out_bank.debit == Decimal("0.00")
    assert out_bank.credit == rows[1].abs_amount
    assert out_counter.debit == rows[1].abs_amount
    assert out_counter.credit == Decimal("0.00")


def _save_xlsx(path: Path, rows: list[list[object]]) -> Path:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for row in rows:
        ws.append(row)
    wb.save(path)
    return path


def test_all_bank_profiles_are_registered() -> None:
    profiles = set(list_builtin_profiles())
    expected = {
        "standard",
        "signed_amount",
        "akbank_csv",
        "akpos_csv",
        "garanti_xlsx",
        "qnb_xlsx",
        "vakifbank_xlsx",
        "isbank_xlsx",
    }
    assert expected.issubset(profiles)


def test_akbank_csv_profile_synthetic(tmp_path: Path) -> None:
    path = tmp_path / "akbank_sentetik.csv"
    content = "\n".join(
        [
            "Şube;0001;",
            "IBAN;TR00 0000 0000 0000 0000 0000 00;",
            "",
            "Tarih;Tutar;Bakiye;Açıklama;",
            "2026-01-15-10.20.30.123456;1.250,50;5.250,50;Örnek Tahsilat A.Ş.;",
            "2026-01-16-11.05.00.000001;-320,25;4.930,25;EFT Ücreti ve BSMV;",
        ]
    )
    path.write_bytes(content.encode("cp1254"))

    assert detect_statement_profile(path) == "akbank_csv"
    rows = parse_statement_file(path, load_profile("akbank_csv"))
    assert len(rows) == 2
    assert rows[0].txn_date == date(2026, 1, 15)
    assert rows[0].abs_amount == Decimal("1250.50")
    assert rows[1].txn_date == date(2026, 1, 16)
    assert rows[1].abs_amount == Decimal("320.25")
    _assert_102_booking(rows)


def test_akpos_csv_profile_synthetic(tmp_path: Path) -> None:
    path = tmp_path / "akpos_sentetik.csv"
    content = "\n".join(
        [
            "Sube,0001,,",
            "IBAN,TR00 0000 0000 0000 0000 0000 00,,",
            "",
            "Tarih,Tutar,Bakiye,Açýklama",
            '2026-02-01-09.15.00.100000,"2.400,00","12.400,00",POS Gün Sonu Settlement',
            '2026-02-02-09.16.00.200000,"-48,00","12.352,00",POS Komisyon Kesintisi',
        ]
    )
    path.write_text(content, encoding="utf-8-sig")

    assert detect_statement_profile(path) == "akpos_csv"
    rows = parse_statement_file(path, load_profile("akpos_csv"))
    assert len(rows) == 2
    assert rows[0].txn_date == date(2026, 2, 1)
    assert rows[0].abs_amount == Decimal("2400.00")
    assert "POS" in rows[0].description
    assert rows[1].abs_amount == Decimal("48.00")
    _assert_102_booking(rows)


def test_garanti_xlsx_profile_synthetic(tmp_path: Path) -> None:
    path = _save_xlsx(
        tmp_path / "garanti_sentetik.xlsx",
        [
            ["Hesap", "001 - 0000001 TL"],
            ["IBAN", "TR00 0000 0000 0000 0000 0000 00"],
            [],
            ["Tarih", "Açıklama", "Etiket", "Tutar", "Bakiye", "Dekont No"],
            ["10/03/2026", "Örnek Satıcı Ödemesi", "FAST", -750.5, 4249.5, "2026-03-10-12.00.00"],
            ["11/03/2026", "Örnek Müşteri Tahsilatı", "HAVALE", 1500.0, 5749.5, "DEK-002"],
        ],
    )

    assert detect_statement_profile(path) == "garanti_xlsx"
    rows = parse_statement_file(path, load_profile("garanti_xlsx"))
    assert len(rows) == 2
    assert rows[0].txn_date == date(2026, 3, 10)
    assert rows[0].direction == "out"
    assert rows[0].abs_amount == Decimal("750.5")
    assert rows[1].direction == "in"
    assert rows[1].reference == "DEK-002"
    _assert_102_booking([rows[1], rows[0]])


def test_qnb_xlsx_profile_synthetic(tmp_path: Path) -> None:
    path = _save_xlsx(
        tmp_path / "qnb_sentetik.xlsx",
        [
            ["Unvan:", "Örnek Firma A.Ş."],
            ["Vkn:", "0000000000"],
            [
                "İşlem Tarihi",
                "Valör Tarihi",
                "Kanal*",
                "B/A",
                "İşlem Açıklaması",
                "Tutar",
                "Bakiye",
                "Fiş No",
                "Fiş\n Açıklama",
            ],
            [None, None, None, None, "Açılış Bakiyesi", None, 0.0, None, None],
            [
                "05/04/2026",
                "05/04/2026",
                "IN",
                "A",
                "Kısa",
                3000.0,
                3000.0,
                "1001",
                "Detay Tahsilat",
            ],
            ["06/04/2026", "06/04/2026", "IN", "B", "Kısa", -125.25, 2874.75, "1002", "Komisyon"],
        ],
    )

    assert detect_statement_profile(path) == "qnb_xlsx"
    rows = parse_statement_file(path, load_profile("qnb_xlsx"))
    assert len(rows) == 2
    assert rows[0].txn_date == date(2026, 4, 5)
    assert rows[0].description == "Detay Tahsilat"
    assert rows[0].reference == "1001"
    assert rows[1].abs_amount == Decimal("125.25")
    _assert_102_booking(rows)


def test_vakifbank_xlsx_profile_synthetic(tmp_path: Path) -> None:
    headers = [
        "HESAP NO",
        "FİŞ NO",
        "HAREKET TARIH",
        "İŞLEM TARİHİ",
        "KART NO",
        "İŞLEM",
        "TUTAR",
        "BAKİYE",
        "KANAL",
        "İŞLEM NO",
        "REFERANS",
        "HAVALE",
        "REF NO",
        "TCKN",
        "VKN",
        "B/A",
        "AÇIKLAMA",
    ]
    path = _save_xlsx(
        tmp_path / "vakifbank_sentetik.xlsx",
        [
            ["VB MÜŞTERİ NO", "0000000"],
            ["IBAN", "TR00 0000 0000 0000 0000 0000 00"],
            headers,
            [
                "0000001",
                0,
                "12.05.2026 14:30",
                "12.05.2026",
                None,
                "HAVALE",
                5000.0,
                15000.0,
                "INTERNET",
                "90001",
                None,
                None,
                None,
                None,
                "0000000000",
                "A",
                "Örnek Müşteri Tahsilat",
            ],
            [
                "0000001",
                0,
                "13.05.2026 09:00",
                "13.05.2026",
                None,
                "MASRAF",
                -15.5,
                14984.5,
                "OTOMATIK",
                "90002",
                None,
                None,
                None,
                None,
                "0000000000",
                "B",
                "EFT Masrafı ve BSMV",
            ],
        ],
    )

    assert detect_statement_profile(path) == "vakifbank_xlsx"
    rows = parse_statement_file(path, load_profile("vakifbank_xlsx"))
    assert len(rows) == 2
    assert rows[0].txn_date == date(2026, 5, 12)
    assert rows[0].abs_amount == Decimal("5000.0")
    assert rows[0].reference == "90001"
    assert rows[1].abs_amount == Decimal("15.5")
    _assert_102_booking(rows)


def test_isbank_xlsx_profile_synthetic(tmp_path: Path) -> None:
    path = _save_xlsx(
        tmp_path / "isbank_sentetik.xlsx",
        [
            ["Hesap Özeti"],
            ["IBAN:", "TR00 0000 0000 0000 0000 0000 00"],
            [
                "Tarih/Saat",
                "Valör",
                "Kanal/Şube",
                "İşlem Tutarı*",
                "Bakiye",
                "Ek Hesap\nBakiyesi",
                "İşlem",
                "İşlem Tipi",
                "Açıklama",
                "Referans",
            ],
            [
                "20/06/2026-10:15:30",
                "20/06/2026",
                "INT",
                1000.0,
                1000.0,
                0.0,
                "HV",
                "HAVALE",
                "Sentetik Giriş",
                "REF101",
            ],
            [
                "21/06/2026-16:45:00",
                "21/06/2026",
                "INT",
                -250.75,
                749.25,
                0.0,
                "EF",
                "EFT",
                "Sentetik Çıkış",
                "REF102",
            ],
            [
                "22/06/2026-08:00:00",
                "22/06/2026",
                "SYS",
                0.0,
                749.25,
                0.0,
                "BL",
                "BILGI",
                "Not",
                "",
            ],
        ],
    )

    assert detect_statement_profile(path) == "isbank_xlsx"
    rows = parse_statement_file(path, load_profile("isbank_xlsx"))
    assert len(rows) == 2
    assert rows[0].txn_date == date(2026, 6, 20)
    assert rows[0].abs_amount == Decimal("1000.0")
    assert rows[0].reference == "REF101"
    assert rows[1].txn_date == date(2026, 6, 21)
    assert rows[1].abs_amount == Decimal("250.75")
    _assert_102_booking(rows)


def test_isbank_system_zero_row_skipped_and_dash_timestamp_parsed(tmp_path: Path) -> None:
    path = _save_xlsx(
        tmp_path / "isbank_sistem.xlsx",
        [
            [
                "Tarih/Saat",
                "Valör",
                "Kanal/Şube",
                "İşlem Tutarı*",
                "Bakiye",
                "Ek Hesap\nBakiyesi",
                "İşlem",
                "İşlem Tipi",
                "Açıklama",
                "Referans",
            ],
            [
                "30/07/2026-17:37:09",
                "30/07/2026",
                "SYS",
                0.0,
                1000.0,
                0.0,
                "SI",
                "Sistem",
                "Sıfır Tutarlı Sistem Satırı",
                "SYS1",
            ],
            [
                "30/07/2026-17:38:09",
                "30/07/2026",
                "INT",
                -450.25,
                549.75,
                0.0,
                "EF",
                "EFT",
                "Gerçek Ödeme",
                "REF9",
            ],
        ],
    )
    rows = parse_statement_file(path, load_profile("isbank_xlsx"))
    assert len(rows) == 1
    assert rows[0].txn_date == date(2026, 7, 30)
    assert rows[0].direction == "out"
    assert rows[0].abs_amount == Decimal("450.25")
    assert rows[0].reference == "REF9"


def test_ba_flag_overrides_unsigned_amounts_for_qnb_and_vakifbank(tmp_path: Path) -> None:
    """İşaretsiz pozitif tutar gelse bile B/A sütunu ('A'->102 Borç, 'B'->102 Alacak) belirler."""
    qnb_path = _save_xlsx(
        tmp_path / "qnb_unsigned.xlsx",
        [
            [
                "İşlem Tarihi",
                "Valör Tarihi",
                "Kanal*",
                "B/A",
                "İşlem Açıklaması",
                "Tutar",
                "Bakiye",
                "Fiş No",
                "Fiş\n Açıklama",
            ],
            ["01/07/2026", "01/07/2026", "IN", "A", "Kısa", 800.0, 800.0, "1", "Giriş"],
            ["02/07/2026", "02/07/2026", "IN", "B", "Kısa", 200.0, 600.0, "2", "Çıkış"],
        ],
    )
    _assert_102_booking(parse_statement_file(qnb_path, load_profile("qnb_xlsx")))

    vb_path = _save_xlsx(
        tmp_path / "vb_unsigned.xlsx",
        [
            [
                "HESAP NO",
                "FİŞ NO",
                "HAREKET TARIH",
                "İŞLEM TARİHİ",
                "KART NO",
                "İŞLEM",
                "TUTAR",
                "BAKİYE",
                "KANAL",
                "İŞLEM NO",
                "REFERANS",
                "HAVALE",
                "REF NO",
                "TCKN",
                "VKN",
                "B/A",
                "AÇIKLAMA",
            ],
            [
                "1",
                0,
                "01.07.2026 10:00",
                "01.07.2026",
                None,
                "HV",
                900.0,
                900.0,
                "IN",
                "10",
                None,
                None,
                None,
                None,
                "0",
                "A",
                "Tahsilat",
            ],
            [
                "1",
                0,
                "02.07.2026 10:00",
                "02.07.2026",
                None,
                "EF",
                300.0,
                600.0,
                "IN",
                "11",
                None,
                None,
                None,
                None,
                "0",
                "B",
                "Ödeme",
            ],
        ],
    )
    _assert_102_booking(parse_statement_file(vb_path, load_profile("vakifbank_xlsx")))


def test_auto_discover_recognizes_all_bank_statements(tmp_path: Path) -> None:
    test_akbank_csv_profile_synthetic(tmp_path)
    test_akpos_csv_profile_synthetic(tmp_path)
    test_garanti_xlsx_profile_synthetic(tmp_path)
    test_qnb_xlsx_profile_synthetic(tmp_path)
    test_vakifbank_xlsx_profile_synthetic(tmp_path)
    test_isbank_xlsx_profile_synthetic(tmp_path)

    discovered = discover_workspace_files(tmp_path)
    assert len(discovered.statements) == 6
    assert not discovered.charts
    assert not discovered.journals_xlsx
    assert not discovered.unknown
