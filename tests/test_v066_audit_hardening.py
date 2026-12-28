"""v0.6.6 denetim sertleştirme (Tier 1/2/3) regresyon testleri."""

from __future__ import annotations

import json
import subprocess
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest
from openpyxl import Workbook

from bank2luca import auto_discover, llm_client, pdf_reader
from bank2luca.booked_ledger import (
    _is_muavin_summary_row,
    parse_luca_muavin_xlsx,
    parse_prior_luca_output_xlsx,
)
from bank2luca.journal_learner import (
    is_yevmiye_xml_member,
    parse_luca_yevmiye_xlsx,
    read_edefter_xml,
    read_edefter_xml_bytes,
)
from bank2luca.luca_writer import (
    LUCA_HEADERS,
    build_voucher_lines_with_stats,
)
from bank2luca.memory import MemoryStore
from bank2luca.models import MatchDecision, ProfileConfig, StatementRow
from bank2luca.reversal_pairs import is_matching_reversal_pair
from bank2luca.safe_xml import _ZipLimitError, iter_zip_xml_members
from bank2luca.sanitizer import extract_exchange_rate
from bank2luca.statement_parser import (
    apply_bank_currency_fallback,
    parse_statement_file_with_warnings,
)
from bank2luca.tabular import detect_csv_encoding, parse_turkish_decimal, read_csv_rows
from bank2luca.text_safety import normalize_doc_no
from bank2luca.workspace import atomic_write_text


def test_parse_prior_luca_output_xlsx_reads_all_sheets(tmp_path: Path) -> None:
    xlsx = tmp_path / "20261201_ekstre_luca_fis.xlsx"
    wb = Workbook()
    ws1 = wb.active
    assert ws1 is not None
    ws1.title = "Luca_Fis_01"
    ws1.append(list(LUCA_HEADERS))
    ws1.append(
        [
            "BNK-20261201-0001",
            "01.12.2026",
            "Aktarım",
            "102.01.001",
            "DOC1",
            "01.12.2026",
            "Tahsilat 1",
            100.0,
            0.0,
            None,
            "MF",
            "TRY",
            None,
            None,
        ]
    )
    ws2 = wb.create_sheet(title="Luca_Fis_02")
    ws2.append(list(LUCA_HEADERS))
    ws2.append(
        [
            "BNK-20261202-0002",
            "02.12.2026",
            "Aktarım",
            "102.01.001",
            "DOC2",
            "02.12.2026",
            "Ödeme 2",
            0.0,
            250.0,
            None,
            "MF",
            "TRY",
            None,
            None,
        ]
    )
    wb.save(xlsx)

    entries = parse_prior_luca_output_xlsx(xlsx)
    assert len(entries) == 2
    assert {e.entry_no for e in entries} == {"BNK-20261201-0001", "BNK-20261202-0002"}


def test_parse_luca_muavin_and_yevmiye_multi_sheet(tmp_path: Path) -> None:
    muavin = tmp_path / "muavin_102.xlsx"
    wb_m = Workbook()
    m1 = wb_m.active
    assert m1 is not None
    m1.append(["Hesap Kodu", "Tarih", "Fiş No", "Açıklama", "Borç", "Alacak"])
    m1.append(["102.01.001", "01.12.2026", "F1", "Bakiye devir işlemi", 100.0, 0.0])
    m2 = wb_m.create_sheet("Sayfa2")
    m2.append(["Hesap Kodu", "Tarih", "Fiş No", "Açıklama", "Borç", "Alacak"])
    m2.append(["102.01.001", "02.12.2026", "F2", "Toplam: kira ödemesi", 0.0, 50.0])
    m2.append(["", "02.12.2026", "GENEL TOPLAM", "", 100.0, 50.0])
    wb_m.save(muavin)

    m_entries = parse_luca_muavin_xlsx(muavin)
    assert len(m_entries) == 2
    assert {e.entry_no for e in m_entries} == {"F1", "F2"}

    yevmiye = tmp_path / "yevmiye.xlsx"
    wb_y = Workbook()
    y1 = wb_y.active
    assert y1 is not None
    y1.append(["Fiş No", "Tarih", "Hesap Kodu", "Açıklama", "Borç", "Alacak"])
    y1.append(["10", "01.01.2026", "102.01.001", "Ocak hareket", 100.0, 0.0])
    y1.append(["10", "01.01.2026", "120.01.001", "Ocak cari", 0.0, 100.0])
    y2 = wb_y.create_sheet("Subat")
    y2.append(["Fiş No", "Tarih", "Hesap Kodu", "Açıklama", "Borç", "Alacak"])
    y2.append(["10", "01.02.2026", "102.01.001", "Şubat hareket", 200.0, 0.0])
    y2.append(["10", "01.02.2026", "320.01.001", "Şubat cari", 0.0, 200.0])
    y2.append(["11", "gecersiz", "102.01.001", "Hatalı tarih", 50.0, 0.0])
    wb_y.save(yevmiye)

    y_warnings: list[str] = []
    y_entries = parse_luca_yevmiye_xlsx(yevmiye, warnings=y_warnings)
    jan_bank = [
        e for e in y_entries if e.entry_date == date(2026, 1, 1) and e.account_code == "102.01.001"
    ]
    feb_bank = [
        e for e in y_entries if e.entry_date == date(2026, 2, 1) and e.account_code == "102.01.001"
    ]
    assert jan_bank[0].counterpart_codes == ("120.01.001",)
    assert feb_bank[0].counterpart_codes == ("320.01.001",)
    assert any("tarihi ayrıştırılamayan 1 satır" in w for w in y_warnings)


def test_parse_statement_file_with_warnings_surfaces_anomalies(tmp_path: Path) -> None:
    csv_path = tmp_path / "split.csv"
    csv_path.write_text(
        "Tarih;Açıklama;Borç;Alacak\n"
        "01.12.2026;Geçerli satır;100,00;0,00\n"
        "hatali-tarih;Bozuk tarih;50,00;0,00\n"
        "02.12.2026;Bozuk tutar;abc;0,00\n"
        "03.12.2026;Çift dolu;25,00;10,00\n"
        "04.12.2026;Sıfır ayraç;0,00;0,00\n"
        ";Boş tarih;0,00;0,00\n",
        encoding="utf-8",
    )
    profile = ProfileConfig(
        name="test_split",
        mode="split_columns",
        columns={
            "date": ("tarih",),
            "description": ("aciklama",),
            "debit": ("borc",),
            "credit": ("alacak",),
        },
    )
    rows, warnings = parse_statement_file_with_warnings(csv_path, profile)
    assert len(rows) == 1
    assert any("tarih ayrıştırılamadı" in w for w in warnings)
    assert any("tutar ayrıştırılamadı" in w for w in warnings)
    assert any("hem Borç hem Alacak dolu" in w for w in warnings)


def test_apply_bank_currency_fallback_preserves_explicit_try() -> None:
    explicit_try = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 1),
        description="Açık TL",
        amount=Decimal("100.00"),
        direction="in",
        currency="TRY",
        currency_explicit=True,
    )
    default_try = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 1),
        description="Varsayılan TL",
        amount=Decimal("200.00"),
        direction="in",
        currency="TRY",
        currency_explicit=False,
    )
    updated, changed = apply_bank_currency_fallback([explicit_try, default_try], "USD")
    assert changed == 1
    assert updated[0].currency == "TRY"
    assert updated[1].currency == "USD"


def test_pdf_currency_detection_and_unresolved_fx_warning() -> None:
    assert pdf_reader._detect_pdf_currency("Hesap Özeti\nPara Birimi: USD\n") == ("USD", True)
    assert pdf_reader._detect_pdf_currency("Tutar: 100,00 EUR\n") == ("EUR", True)
    assert pdf_reader._detect_pdf_currency("100,00 USD ve 50,00 EUR karışık") == ("TRY", False)

    fake_pdf_words = [
        {"text": "Tarih", "x0": 10, "x1": 40, "top": 100, "bottom": 110},
        {"text": "Açıklama", "x0": 80, "x1": 140, "top": 100, "bottom": 110},
        {"text": "Tutar", "x0": 300, "x1": 340, "top": 100, "bottom": 110},
        {"text": "Bakiye", "x0": 400, "x1": 450, "top": 100, "bottom": 110},
        {"text": "01.12.2026", "x0": 10, "x1": 60, "top": 120, "bottom": 130},
        {"text": "Tahsilat", "x0": 80, "x1": 120, "top": 120, "bottom": 130},
        {"text": "100,00", "x0": 300, "x1": 335, "top": 120, "bottom": 130},
        {"text": "1.100,00", "x0": 400, "x1": 445, "top": 120, "bottom": 130},
    ]

    class _FakePage:
        width = 600.0
        edges: list[dict] = []

        def extract_text(self) -> str:
            return (
                "Banka Hesap Özeti\n"
                "Para Birimi: EUR\n"
                "Dönem Başı Bakiye: 1.000,00\n"
                "Tarih Açıklama Tutar Bakiye\n"
                "01.12.2026 Tahsilat 100,00 1.100,00\n"
            )

        def extract_words(self, **_kwargs):
            return fake_pdf_words

    class _FakePdf:
        pages = [_FakePage()]

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return None

    with patch.object(pdf_reader.pdfplumber, "open", return_value=_FakePdf()):
        res = pdf_reader.read_pdf_statement(Path("dummy.pdf"))
    assert len(res.rows) == 1
    assert res.rows[0].currency == "EUR"
    assert res.rows[0].currency_explicit is True

    class _AmbigPage(_FakePage):
        def extract_text(self) -> str:
            return (
                "Banka Hesap Özeti\n"
                "USD EUR işlem özeti\n"
                "Dönem Başı Bakiye: 1.000,00\n"
                "Tarih Açıklama Tutar Bakiye\n"
                "01.12.2026 Tahsilat 100,00 1.100,00\n"
            )

    class _AmbigPdf(_FakePdf):
        pages = [_AmbigPage()]

    with patch.object(pdf_reader.pdfplumber, "open", return_value=_AmbigPdf()):
        res_ambig = pdf_reader.read_pdf_statement(Path("ambig.pdf"))
    assert res_ambig.rows[0].currency == "TRY"
    assert res_ambig.rows[0].currency_explicit is False
    assert any("para birimi kesinleştirilemedi" in w for w in res_ambig.warnings)


def test_run_libreoffice_convert_ignores_stale_xlsx_and_handles_oserror(tmp_path: Path) -> None:
    xls = tmp_path / "-weird.xls"
    xls.write_bytes(b"old-xls")
    stale_xlsx = tmp_path / "-weird.xlsx"
    stale_xlsx.write_bytes(b"stale-xlsx")

    failed_proc = subprocess.CompletedProcess(args=["soffice"], returncode=1)
    with patch.object(auto_discover.subprocess, "run", return_value=failed_proc):
        assert auto_discover._run_libreoffice_convert("/usr/bin/soffice", xls) is None
    assert xls.exists()
    assert stale_xlsx.read_bytes() == b"stale-xlsx"

    with patch.object(auto_discover.subprocess, "run", side_effect=OSError("missing")):
        assert auto_discover._run_libreoffice_convert("/usr/bin/soffice", xls) is None
    assert xls.exists()


def test_reversal_pair_checks_currency_and_empty_counterparty() -> None:
    usd_out = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 1),
        description="Giden ödeme",
        amount=Decimal("-100.00"),
        direction="out",
        currency="USD",
        counterparty="ACME LTD",
    )
    eur_refund = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 1),
        description="ACME LTD tarafına giden işlemin iadesi",
        amount=Decimal("100.00"),
        direction="in",
        currency="EUR",
        counterparty="ACME LTD",
    )
    assert is_matching_reversal_pair(eur_refund, usd_out) is False

    empty_out = StatementRow(
        row_index=3,
        txn_date=date(2026, 12, 1),
        description="Giden",
        amount=Decimal("-50.00"),
        direction="out",
        currency="TRY",
        counterparty="",
        reference="",
    )
    empty_refund = StatementRow(
        row_index=4,
        txn_date=date(2026, 12, 1),
        description="giden işlemin iadesi",
        amount=Decimal("50.00"),
        direction="in",
        currency="TRY",
        counterparty="",
        reference="",
    )
    assert is_matching_reversal_pair(empty_refund, empty_out) is False

    same_ref_out = StatementRow(
        row_index=5,
        txn_date=date(2026, 12, 1),
        description="Giden",
        amount=Decimal("-50.00"),
        direction="out",
        currency="TRY",
        reference="REF-123",
    )
    same_ref_refund = StatementRow(
        row_index=6,
        txn_date=date(2026, 12, 1),
        description="giden işlemin iadesi",
        amount=Decimal("50.00"),
        direction="in",
        currency="TRY",
        reference="REF-123",
    )
    assert is_matching_reversal_pair(same_ref_refund, same_ref_out) is True


def test_journal_learner_dates_utf16_and_size_cap(tmp_path: Path) -> None:
    bad_date_xml = (
        b"<gl-cor:accountingEntries xmlns:gl-cor='urn:x'>"
        b"<gl-cor:entryHeader>"
        b"<gl-cor:entryNumber>1</gl-cor:entryNumber>"
        b"<gl-cor:enteredDate>not-a-date</gl-cor:enteredDate>"
        b"<gl-cor:entryDetail><gl-cor:accountMainID>102</gl-cor:accountMainID>"
        b"<gl-cor:amount>10</gl-cor:amount><gl-cor:debitCreditCode>D</gl-cor:debitCreditCode>"
        b"</gl-cor:entryDetail>"
        b"</gl-cor:entryHeader></gl-cor:accountingEntries>"
    )
    warns: list[str] = []
    assert read_edefter_xml_bytes(bad_date_xml, warnings=warns) == []
    assert any("tarihi ayrıştırılamayan 1 fiş" in w for w in warns)

    utf16_head = "<gl-cor:accountingEntries><gl-cor:entryHeader>".encode("utf-16")
    assert is_yevmiye_xml_member("2026-Y-0001.xml", utf16_head) is True

    huge_xml = tmp_path / "huge.xml"
    huge_xml.write_bytes(b"<x/>")
    with (
        patch("bank2luca.journal_learner.MAX_ZIP_MEMBER_BYTES", 2),
        pytest.raises(ValueError, match="boyut sınırını aşıyor"),
    ):
        read_edefter_xml(huge_xml)


def test_csv_multiline_leading_blank_utf8_tail_and_fx_rate(tmp_path: Path) -> None:
    csv_path = tmp_path / "multi.csv"
    csv_path.write_text(
        '\n\nTarih;Açıklama;Tutar\n01.12.2026;"İlk satır\nİkinci satır";100,00\n',
        encoding="utf-8",
    )
    rows = read_csv_rows(csv_path, delimiter=";")
    assert len(rows) == 2
    assert rows[1][1] == "İlk satır\nİkinci satır"

    # Multi-byte Turkish character 'Ş' (0xC5 0x9E) straddling byte 65536
    split_csv = tmp_path / "split_utf8.csv"
    split_csv.write_bytes(b"a" * 65535 + "Ş".encode())
    assert detect_csv_encoding(split_csv) == "utf-8-sig"

    assert parse_turkish_decimal("34.125", allow_thousands_dot=False) == Decimal("34.125")
    assert parse_turkish_decimal("1.250", allow_thousands_dot=True) == Decimal("1250")
    _, rate = extract_exchange_rate("Döviz satış kur: 34.125")
    assert rate == Decimal("34.125")


def test_muavin_summary_guard_and_akpos_fx_and_zero_count() -> None:
    assert (
        _is_muavin_summary_row(
            ["01.12.2026", "F1", "Bakiye devir işlemi", "100"], description_idx=2
        )
        is False
    )
    assert _is_muavin_summary_row(["", "GENEL TOPLAM", "", "100"], description_idx=2) is True

    fx_akpos = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 1),
        description="AKPOS",
        amount=Decimal("100.00"),
        direction="in",
        currency="USD",
        commission_amount=Decimal("2.00"),
        commission_account_code="770.01.001",
    )
    zero_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 1),
        description="Zero",
        amount=Decimal("0.00"),
        direction="in",
    )
    dec = MatchDecision(account_code="108.01.001", source="rule", confidence=0.9, reason="test")
    with pytest.raises(ValueError, match="yalnızca TRY"):
        build_voucher_lines_with_stats([(fx_akpos, dec)], bank_account_code="102.01.001")

    lines, skipped_zero = build_voucher_lines_with_stats(
        [(zero_row, dec)],
        bank_account_code="102.01.001",
    )
    assert lines == []
    assert skipped_zero == 1


def test_non_finite_float_doc_no_atomic_write_ollama_zip_limit_and_bank_map(
    tmp_path: Path,
) -> None:
    assert normalize_doc_no(float("inf")) == ""
    assert normalize_doc_no(float("-inf")) == ""
    assert normalize_doc_no(float("nan")) == ""

    target = tmp_path / "state.json"
    with (
        patch.object(Path, "replace", side_effect=RuntimeError("boom")),
        pytest.raises(RuntimeError, match="boom"),
    ):
        atomic_write_text(target, "{}")
    assert not list(tmp_path.glob("*.tmp"))

    with (
        patch.object(llm_client.shutil, "which", return_value="/usr/bin/ollama"),
        patch.object(llm_client.subprocess, "Popen", side_effect=OSError("no exec")),
    ):
        assert llm_client._start_ollama_serve() is False

    inner_zip = tmp_path / "inner.zip"
    with zipfile.ZipFile(inner_zip, "w") as zf:
        zf.writestr("a.xml", b"<root/>" * 20)
    outer_zip = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer_zip, "w") as zf:
        zf.write(inner_zip, arcname="inner.zip")
    with zipfile.ZipFile(outer_zip) as zf, pytest.raises(_ZipLimitError):
        list(iter_zip_xml_members(zf, max_depth=1, max_bytes=10))

    store = MemoryStore()
    store.learn_bank_account("TR11", "102.01.001")
    inc_path = tmp_path / "import.json"
    inc_path.write_text(
        json.dumps(
            {
                "mappings": {},
                "ingested_files": {},
                "bank_map": {"TR11": "102.99.999", "TR22": "102.02.002"},
            }
        ),
        encoding="utf-8",
    )
    stats = store.import_from(inc_path)
    assert stats["bank_map"] == 1
    assert store.bank_map["TR11"] == "102.01.001"
    assert store.bank_map["TR22"] == "102.02.002"
