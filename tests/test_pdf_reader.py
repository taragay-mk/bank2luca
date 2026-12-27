"""Dijital banka ekstresi PDF okuyucu (pdfplumber koordinat mock'ları) sentetik testleri."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

import bank2luca.pdf_reader as pdf_mod
from bank2luca.auto_discover import discover_directory
from bank2luca.chart import ChartOfAccounts, match_bank_account_candidates
from bank2luca.models import AccountInfo, StatementRow
from bank2luca.rules_engine import match_generic_accounting_rule
from bank2luca.sanitizer import build_clean_description, is_self_transfer_description


def _word(text: str, x0: float, x1: float, top: float, bottom: float | None = None) -> dict:
    return {
        "text": text,
        "x0": x0,
        "x1": x1,
        "top": top,
        "bottom": bottom if bottom is not None else top + 8.0,
    }


class _FakePage:
    def __init__(
        self,
        text: str,
        words: list[dict[str, Any]],
        *,
        width: float = 595.0,
        edges: list[dict[str, Any]] | None = None,
    ) -> None:
        self._text = text
        self._words = words
        self.width = width
        self.edges = edges or []
        self.seen_x_tolerance: float | None = None

    def extract_text(self) -> str:
        return self._text

    def extract_words(self, x_tolerance: float = 3.0, **_kwargs: Any) -> list[dict[str, Any]]:
        self.seen_x_tolerance = x_tolerance
        return list(self._words)


class _FakePdf:
    def __init__(self, pages: list[_FakePage]) -> None:
        self.pages = pages

    def __enter__(self) -> _FakePdf:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None


def test_a_scanned_empty_pdf_rejected_without_ocr(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = tmp_path / "taranmis_ekstre.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 empty synthetic")
    monkeypatch.setattr(
        pdf_mod.pdfplumber,
        "open",
        lambda _p: _FakePdf([_FakePage("", [])]),
    )
    res = pdf_mod.read_pdf_statement(pdf_path)
    assert res.is_scanned is True
    assert res.rows == []
    assert pdf_mod.SCANNED_PDF_WARNING in res.warnings

    discovered = discover_directory(tmp_path, max_depth=1)
    assert not discovered.statements
    assert pdf_mod.SCANNED_PDF_WARNING in discovered.notes


def test_b_vakif_katilim_reverse_order_centered_header_and_split_iban(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = tmp_path / "katilim_ozet.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 synthetic")
    header_text = (
        "Sayın ORNEK A.S.\n"
        "IBAN: TR75 0021 0000 0000 0000\n"
        "0001 01\n"
        "Dönem Başı Devreden Bakiye: 1.000,00\n"
        "İşlem Tarihi Açıklama Tutar Bakiye"
    )
    words = [
        # Çok satırlı, ortalanmış başlık bandı
        _word("İşlem", 40, 68, 100),
        _word("Tarihi", 40, 68, 109),
        _word("Açıklama", 240, 290, 104),  # kasıtlı sağda/ortalı
        _word("Tutar", 420, 455, 104),
        _word("Bakiye", 510, 550, 104),
        # Ters kronolojik: üstte daha yeni hareket (1.000 -> 1.500 -> 1.200)
        _word("02.12.2026", 35, 85, 140),
        _word("fast", 110, 130, 140),
        _word("gelen-", 132, 160, 140),
        _word("MUSTERI", 162, 200, 140),
        _word("-300,00", 420, 460, 140),
        _word("1.200,00", 505, 555, 140),
        _word("01.12.2026", 35, 85, 155),
        _word("Tahsilat", 110, 150, 155),
        _word("500,00", 420, 460, 155),
        _word("1.500,00", 505, 555, 155),
    ]
    monkeypatch.setattr(
        pdf_mod.pdfplumber,
        "open",
        lambda _p: _FakePdf([_FakePage(header_text, words)]),
    )
    res = pdf_mod.read_pdf_statement(pdf_path)
    assert res.iban == "TR750021000000000000000101"
    assert len(res.rows) == 2
    # Ters kronolojik -> kronolojik sıraya çevrilmeli
    assert res.rows[0].txn_date == date(2026, 12, 1)
    assert res.rows[0].direction == "in"
    assert res.rows[1].txn_date == date(2026, 12, 2)
    assert res.rows[1].direction == "out"

    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.07.0001",
                name="Katılım TL TR75**0101",
                currency="TRY",
                currency_explicit=True,
            )
        ]
    )
    matched, _ = match_bank_account_candidates(pdf_path, chart)
    assert matched is not None and matched.code == "102.07.0001"


def test_c_cross_page_description_4dp_amounts_and_masked_iban(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = tmp_path / "finans_ekstre.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 synthetic")
    p1_text = (
        "IBAN: TR53002060010104930*******\n"
        "Dönem Başı Devreden Bakiye: 100000.0000\n"
        "Tarih Açıklama Tutar Bakiye\n"
        "10.12.2026 İlk parça -43562.5000 56437.5000"
    )
    p1_words = [
        _word("Tarih", 35, 65, 100),
        _word("Açıklama", 150, 200, 100),
        _word("Tutar", 380, 420, 100),
        _word("Bakiye", 480, 520, 100),
        _word("10.12.2026", 35, 85, 130),
        _word("İlk", 110, 130, 130),
        _word("parça", 132, 160, 130),
        _word("-43562.5000", 375, 435, 130),
        _word("56437.5000", 475, 535, 130),
    ]
    p2_words = [
        _word("devam", 110, 145, 40),
        _word("açıklama", 148, 195, 40),
        _word("11.12.2026", 35, 85, 130),
        _word("Tahsilat", 110, 155, 130),
        _word("10000.0000", 375, 435, 130),
        _word("66437.5000", 475, 535, 130),
    ]
    monkeypatch.setattr(
        pdf_mod.pdfplumber,
        "open",
        lambda _p: _FakePdf([_FakePage(p1_text, p1_words), _FakePage("devam açıklama", p2_words)]),
    )
    res = pdf_mod.read_pdf_statement(pdf_path)
    assert len(res.rows) == 2
    assert res.rows[0].amount == Decimal("-43562.5000")
    assert "devam açıklama" in res.rows[0].description
    assert res.rows[1].amount == Decimal("10000.0000")

    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.08.0001",
                name="Türkiye Finans TR530020600101049301234567",
                currency="TRY",
                currency_explicit=True,
            )
        ]
    )
    matched, _ = match_bank_account_candidates(pdf_path, chart)
    assert matched is not None and matched.code == "102.08.0001"


def test_d_narrow_xtol_missing_minus_sign_fixed_and_noise_skipped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = tmp_path / "kuveyt_desen.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 synthetic")
    p1 = _FakePage(
        "DönemBaşı Bakiye: 5.000,00\nToplamÇekilen: 2.362,50\nToplamYatırılan: 0,00\n"
        "Tarih Açıklama Tutar Bakiye",
        [
            _word("Tarih", 35, 65, 100),
            _word("Açıklama", 150, 200, 100),
            _word("Tutar", 380, 420, 100),
            _word("Bakiye", 480, 520, 100),
            # Devir Bakiyesi ve Toplam elenmeli
            _word("Devir", 110, 140, 118),
            _word("Bakiyesi", 142, 185, 118),
            _word("5.000,00", 475, 535, 118),
            # Dikey ortalanmış 2 satırlık açıklama + eksi işareti düşmüş çıkış (2.362,50)
            _word("Gayrinakdi", 110, 160, 132),
            _word("15.12.2026", 35, 85, 138),
            _word("2.362,50", 375, 435, 138),
            _word("2.637,50", 475, 535, 138),
            _word("Ücreti", 110, 145, 144),
            _word("Genel", 110, 140, 180),
            _word("Toplam", 142, 180, 180),
        ],
    )
    monkeypatch.setattr(pdf_mod.pdfplumber, "open", lambda _p: _FakePdf([p1]))
    res = pdf_mod.read_pdf_statement(pdf_path)
    assert p1.seen_x_tolerance == 1.1
    assert len(res.rows) == 1
    assert res.rows[0].direction == "out"
    assert res.rows[0].amount == Decimal("-2362.50")
    assert "Gayrinakdi" in res.rows[0].description
    assert "Ücreti" in res.rows[0].description
    assert any("Eksik '-'" in w for w in res.warnings)


def test_e_broken_running_balance_stops_with_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = tmp_path / "bozuk_bakiye.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 synthetic")
    p1 = _FakePage(
        "Tarih Açıklama Tutar Bakiye\n10.12.2026 X 100,00 1000,00\n11.12.2026 Y 50,00 9999,00",
        [
            _word("Tarih", 35, 65, 100),
            _word("Açıklama", 150, 200, 100),
            _word("Tutar", 380, 420, 100),
            _word("Bakiye", 480, 520, 100),
            _word("10.12.2026", 35, 85, 130),
            _word("Satır1", 110, 145, 130),
            _word("100,00", 380, 420, 130),
            _word("1.000,00", 480, 525, 130),
            _word("11.12.2026", 35, 85, 150),
            _word("Satır2", 110, 145, 150),
            _word("50,00", 380, 420, 150),
            _word("9.999,00", 480, 525, 150),
        ],
    )
    monkeypatch.setattr(pdf_mod.pdfplumber, "open", lambda _p: _FakePdf([p1]))
    with pytest.raises(pdf_mod.PdfBalanceValidationError, match="bakiye doğrulaması başarısız"):
        pdf_mod.read_pdf_statement(pdf_path)


def test_f_akbank_pdf_still_skipped_with_ks_note(tmp_path: Path) -> None:
    pdf_path = tmp_path / "Akbank_Ticari_Ozet.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 synthetic")
    discovered = discover_directory(tmp_path, max_depth=1)
    assert not discovered.statements
    assert "Akbank PDF atlandı — komisyon (KS:) kırılımı için CSV kullanın" in discovered.notes


def test_g_participation_bank_sanitizer_and_gayrinakdi_fee_rule() -> None:
    party, clean = build_clean_description(
        "Amr: BETA LOJISTIK LTD. Lhd: ORNEK SIRKET A.S.",
        own_company="ORNEK SIRKET A.S.",
        direction="in",
    )
    assert "BETA LOJISTIK" in party
    assert clean.startswith("BETA LOJISTIK")

    f_party, _ = build_clean_description(
        "fast gelen- GAMMA TICARET A.S.",
        own_company="ORNEK SIRKET A.S.",
        direction="in",
    )
    assert "GAMMA TİC." in f_party

    assert (
        is_self_transfer_description(
            "Lhd: ORNEK SIRKET A.S. Amr: ORNEK SIRKET A.S.",
            own_company="ORNEK SIRKET A.S.",
        )
        is True
    )

    chart = ChartOfAccounts(
        [
            AccountInfo(code="770.01.001", name="Brüt Ücretler"),
            AccountInfo(code="770.02.0010", name="Banka Komisyon ve Masraf Giderleri"),
            AccountInfo(code="300.01.001", name="Finansman Kredisi"),
            AccountInfo(code="780.01.001", name="Finansman Gecikme Giderleri"),
        ]
    )
    fee_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 10),
        description="Gayrinakdi Finansman Dönem Ücreti",
        amount=Decimal("-1200.00"),
        direction="out",
    )
    fee_dec = match_generic_accounting_rule(fee_row, chart)
    assert fee_dec is not None
    assert fee_dec.account_code == "770.02.0010"

    inst_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 11),
        description="Taksit No 5 Hesaptan Tahsilat",
        amount=Decimal("-25000.00"),
        direction="out",
    )
    inst_dec = match_generic_accounting_rule(inst_row, chart)
    assert inst_dec is not None
    assert inst_dec.account_code == "300.01.001"
    assert inst_dec.review_required is True


def test_h_kuveyt_compressed_3_row_block_pairs_all_rows_without_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pdf_path = tmp_path / "kuveyt_sikisik.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 synthetic")
    header_text = (
        "DönemBaşı Bakiye: 28.142,84\n"
        "ToplamÇekilen: 28.142,84\n"
        "ToplamYatırılan: 0,00\n"
        "Tarih Açıklama Tutar Bakiye"
    )
    # 3 sıkışık satır:
    # 1) 23.03.2026: eksisiz çıkış 27.168,75 -> bakiye 974,09 (aynı satırda)
    # 2) 23.06.2026: DATE+BAL y=150.0, AMT y=155.4 (+5.4pt kayık!) 500,00 -> bakiye 474,09
    # 3) 25.06.2026: çıkış -474,09 -> bakiye 0,00
    words = [
        _word("Tarih", 30, 65, 100),
        _word("Açıklama", 150, 210, 100),
        _word("Tutar", 380, 420, 100),
        _word("Bakiye", 480, 525, 100),
        _word("23.03.2026", 30, 82, 130),
        _word("Odeme1", 120, 165, 130),
        _word("27.168,75", 375, 428, 130),
        _word("974,09", 480, 525, 130),
        _word("23.06.2026", 30, 82, 150),
        _word("Odeme2", 120, 165, 150),
        _word("474,09", 480, 525, 150),
        _word("500,00", 380, 425, 155.4),  # 5.4pt kayık satır!
        _word("25.06.2026", 30, 82, 170),
        _word("Odeme3", 120, 165, 170),
        _word("-474,09", 378, 425, 170),
        _word("0,00", 485, 520, 170),
    ]
    monkeypatch.setattr(
        pdf_mod.pdfplumber,
        "open",
        lambda _p: _FakePdf([_FakePage(header_text, words)]),
    )
    res = pdf_mod.read_pdf_statement(pdf_path)
    assert len(res.rows) == 3
    assert [r.txn_date for r in res.rows] == [
        date(2026, 3, 23),
        date(2026, 6, 23),
        date(2026, 6, 25),
    ]
    assert [r.direction for r in res.rows] == ["out", "out", "out"]
    assert [r.balance for r in res.rows] == [
        Decimal("974.09"),
        Decimal("474.09"),
        Decimal("0.00"),
    ]


def test_i_guarantee_letter_fragment_routes_to_bank_fee_never_cari() -> None:
    """Satır kırılımıyla 'teminat' düşen mektup masrafı 770/780'e gider, 120.* carisine düşmez."""
    from bank2luca.models import UNMATCHED_FALLBACK_CODE

    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 20),
        description="mektubu tahsilat (mektupid: 42978) Bankacılık Hizmeti",
        amount=Decimal("-850.00"),
        direction="out",
    )
    chart_with_fee = ChartOfAccounts(
        [
            AccountInfo(code="120.01.001", name="ORNEK BANKACILIK HIZMETI A.S."),
            AccountInfo(code="770.01.001", name="Brüt Ücretler"),
            AccountInfo(code="770.02.005", name="Banka Masraf ve Komisyon Giderleri"),
        ]
    )
    dec = match_generic_accounting_rule(row, chart_with_fee)
    assert dec is not None
    assert dec.account_code == "770.02.005"
    assert dec.source == "rule"
    assert dec.review_required is False

    chart_no_fee = ChartOfAccounts(
        [
            AccountInfo(code="120.01.001", name="ORNEK BANKACILIK HIZMETI A.S."),
            AccountInfo(code="770.01.001", name="Brüt Ücretler"),
        ]
    )
    dec_unresolved = match_generic_accounting_rule(row, chart_no_fee)
    assert dec_unresolved is not None
    assert dec_unresolved.account_code == UNMATCHED_FALLBACK_CODE
    assert dec_unresolved.source == "unmatched"
    assert dec_unresolved.review_required is True


def test_j_digital_pdf_included_in_pass1_cross_statement_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dijital PDF 1. tur çapraz virman indeksine dahil olup CSV karşı bacağını çözer."""
    import bank2luca.cli as cli_mod
    from bank2luca.memory import MemoryStore
    from bank2luca.workspace import WorkspacePaths

    pdf_path = tmp_path / "katilim_pdf.pdf"
    pdf_path.write_bytes(b"%PDF-1.4 synthetic")
    csv_path = tmp_path / "mevduat.csv"
    csv_path.write_text(
        "Tarih;Açıklama;Tutar\n20.08.2026;ORNEK TRANSFER;-15.000,00\n",
        encoding="utf-8-sig",
    )

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Demo Banka TRY", currency="TRY"),
            AccountInfo(code="102.02.001", name="Vakıf Katılım TRY", currency="TRY"),
        ]
    )
    pdf_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 20),
        description="ORNEK TRANSFER",
        amount=Decimal("15000.00"),
        direction="in",
        currency="TRY",
        source_file=pdf_path.name,
    )
    monkeypatch.setattr(
        cli_mod,
        "read_pdf_statement",
        lambda _p: pdf_mod.PdfReadResult(rows=[pdf_row]),
    )
    memory = MemoryStore()
    memory.learn_bank_account(
        f"stem:{pdf_path.stem}",
        "102.02.001",
    )
    memory.learn_bank_account(
        f"stem:{csv_path.stem}",
        "102.01.001",
    )
    ws = WorkspacePaths.from_root(tmp_path)
    cross_idx, _parsed_cache = cli_mod._build_auto_cross_index(
        [pdf_path, csv_path],
        ws,
        chart,
        memory,
        "",
        None,
        None,
        force_flag=True,
    )
    hit = cross_idx.find_counter_leg(
        "102.01.001",
        StatementRow(
            row_index=1,
            txn_date=date(2026, 8, 20),
            description="ORNEK TRANSFER",
            amount=Decimal("-15000.00"),
            direction="out",
            currency="TRY",
        ),
    )
    assert hit is not None
    assert hit.bank_code == "102.02.001"
    assert hit.source_file == pdf_path.name
