"""v0.6.7 denetim düzeltmeleri ve `verify` alt komutu testleri."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook

from bank2luca import cli, pdf_reader
from bank2luca.cli_render import _render_overall_summary
from bank2luca.luca_verifier import verify_luca_workbook
from bank2luca.luca_writer import LUCA_HEADERS, build_voucher_lines, write_luca_workbook
from bank2luca.models import (
    UNMATCHED_FALLBACK_CODE,
    MatchDecision,
    PipelineResult,
    StatementRow,
)
from bank2luca.pipeline import _build_output_paths
from bank2luca.virman_index import IntraCompanyTransferRegistry


def test_detect_pdf_currency_ignores_fx_mentions_in_table_rows() -> None:
    text = (
        "Banka Hesap Özeti\n"
        "Dönem Başı Bakiye: 10.000,00\n"
        "Tarih Açıklama Tutar Bakiye\n"
        "01.12.2026 100,00 USD satış işlemi 3.500,00 13.500,00\n"
    )
    assert pdf_reader._detect_pdf_currency(text) == ("TRY", False)

    header_fx = (
        "Banka Hesap Özeti\n"
        "Dönem Başı Bakiye: 1.000,00 USD\n"
        "Tarih Açıklama Tutar Bakiye\n"
        "01.12.2026 Tahsilat 100,00 1.100,00\n"
    )
    assert pdf_reader._detect_pdf_currency(header_fx) == ("USD", True)


def test_virman_registry_allows_same_day_round_trip_transfers() -> None:
    reg = IntraCompanyTransferRegistry()
    d = date(2026, 12, 1)
    # First leg: A -> B (out from A)
    assert (
        reg.check_and_register(
            txn_date=d,
            bank_code="102.01.001",
            counter_code="102.01.002",
            tl_amount=Decimal("10000.00"),
            source_file="a.xlsx",
            direction="out",
        )
        is None
    )
    # Reverse round-trip transfer: B -> A (out from B) is NOT a duplicate of A's out leg
    assert (
        reg.check_and_register(
            txn_date=d,
            bank_code="102.01.002",
            counter_code="102.01.001",
            tl_amount=Decimal("10000.00"),
            source_file="b.xlsx",
            direction="out",
        )
        is None
    )
    # Matching receipt leg of A -> B (in to B) IS detected as duplicate
    dup = reg.check_and_register(
        txn_date=d,
        bank_code="102.01.002",
        counter_code="102.01.001",
        tl_amount=Decimal("10000.00"),
        source_file="b.xlsx",
        direction="in",
    )
    assert dup == ("a.xlsx", "102.01.001")


def test_build_output_paths_avoids_stem_collisions(tmp_path: Path) -> None:
    reserved: set[Path] = set()
    d = date(2026, 12, 28)
    luca1, rev1 = _build_output_paths(
        tmp_path,
        tmp_path / "Akbank" / "ekstre.xlsx",
        d,
        bank_account_code="102.01.001",
        reserved_paths=reserved,
    )
    luca2, rev2 = _build_output_paths(
        tmp_path,
        tmp_path / "Garanti" / "ekstre.xlsx",
        d,
        bank_account_code="102.01.002",
        reserved_paths=reserved,
    )
    assert luca1 != luca2
    assert rev1 != rev2
    assert "102_01_002" in luca2.name


def test_render_overall_summary_clamps_negative_det_pct(capsys) -> None:
    bad_result = PipelineResult(
        statement_path=Path("x.xlsx"),
        profile_name="standard",
        bank_account_code="102.01.001",
        luca_output_path=Path("out.xlsx"),
        review_report_path=Path("rev.xlsx"),
        row_count=2,
        voucher_count=1,
        voucher_line_count=2,
        matched_count=0,
        unmatched_count=2,
        review_count=2,
        total_in=Decimal("10.00"),
        total_out=Decimal("0.00"),
        llm_used=1,
        layer_counts={"FALLBACK": 2},
    )
    _render_overall_summary([bad_result], dry_run=True)
    captured = capsys.readouterr().out
    assert "-50.0%" not in captured
    assert "0.0%" in captured


def test_verify_luca_workbook_valid_and_cli(tmp_path: Path) -> None:
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 1),
        description="Kira ödemesi",
        amount=Decimal("-1000.00"),
        direction="out",
        reference="DOC-1",
    )
    dec = MatchDecision(account_code="770.01.001", source="rule", confidence=0.95, reason="ok")
    lines = build_voucher_lines([(row, dec)], bank_account_code="102.01.001")
    out_path = tmp_path / "20261201_test_luca_fis.xlsx"
    write_luca_workbook(lines, out_path)

    report = verify_luca_workbook(out_path)
    assert report.ok is True
    assert report.sheet_count == 1
    assert report.row_count == 2
    assert report.voucher_count == 1
    assert report.total_debit == Decimal("1000.00")
    assert report.total_credit == Decimal("1000.00")
    assert cli.main(["verify", str(out_path)]) == 0
    assert cli.main(["verify", str(tmp_path / "missing.xlsx")]) == 1


def test_verify_luca_workbook_catches_errors_and_warnings(tmp_path: Path) -> None:
    bad_xlsx = tmp_path / "bad_luca.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = "Luca_Fis_01"
    ws.append(list(LUCA_HEADERS))
    ws.append(
        [
            "BNK-1",
            "01.12.2026",
            "Açıklama & test",
            UNMATCHED_FALLBACK_CODE,
            "DOC1",
            "02.12.2026",
            "=cmd()",
            100.0,
            0.0,
            None,
            "MF",
            "TRY",
            None,
            None,
        ]
    )
    ws.append(
        [
            "BNK-1",
            "01.12.2026",
            "İkinci satır",
            "102.01.001",
            "DOC2",
            "01.12.2026",
            "Karşı satır",
            0.0,
            50.0,
            None,
            "MF",
            "TRY",
            None,
            None,
        ]
    )
    wb.save(bad_xlsx)

    report = verify_luca_workbook(bad_xlsx)
    assert report.ok is False
    assert any("Fiş Tarihi" in e for e in report.errors)
    assert any("formül öneki" in e for e in report.errors)
    assert any("Fiş dengesiz" in e for e in report.errors)
    assert any("birden fazla Evrak No" in e for e in report.errors)
    assert any(UNMATCHED_FALLBACK_CODE in w for w in report.warnings)
    assert any("e-Defter/cp1254" in w for w in report.warnings)

    bad_hdr = tmp_path / "bad_hdr.xlsx"
    wb2 = Workbook()
    ws2 = wb2.active
    assert ws2 is not None
    ws2.append(["Fiş No", "Tarih"])
    ws2.append(["1", "01.12.2026"])
    wb2.save(bad_hdr)
    assert any("14 sütunlu" in e for e in verify_luca_workbook(bad_hdr).errors)

    assert cli.main(["verify", str(bad_xlsx)]) == 1
