"""luca_writer.py, pipeline.py ve cli.py uçtan uca sentetik testleri."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

import bank2luca.pipeline as pipeline_mod
from bank2luca.cli import main
from bank2luca.luca_writer import (
    LUCA_HEADERS,
    MAX_ROWS_PER_SHEET,
    build_voucher_lines,
    write_luca_workbook,
)
from bank2luca.memory import MemoryStore
from bank2luca.models import MatchDecision, StatementRow
from bank2luca.workspace import WorkspacePaths, load_profile


def test_luca_writer_14_columns_mf_and_400_row_limit(tmp_path: Path) -> None:
    items = []
    for idx in range(1, 206):  # 205 hareket * 2 satır = 410 satır -> 2 sayfa (400 + 10)
        row = StatementRow(
            row_index=idx,
            txn_date=date(2026, 12, 1),
            description=f"=Hareket {idx}",
            amount=Decimal("-100.00"),
            direction="out",
            reference=str(idx),
        )
        decision = MatchDecision(
            account_code="770.01.001",
            source="rule",
            confidence=0.9,
            reason="Test",
        )
        items.append((row, decision))

    lines = build_voucher_lines(items, bank_account_code="102.01.001")
    out_path = tmp_path / "luca_out.xlsx"
    _, sheet_count = write_luca_workbook(lines, out_path, max_rows_per_sheet=MAX_ROWS_PER_SHEET)

    assert sheet_count == 2
    wb = load_workbook(out_path)
    assert len(wb.sheetnames) == 2

    ws1 = wb[wb.sheetnames[0]]
    ws2 = wb[wb.sheetnames[1]]
    headers = tuple(ws1.cell(row=1, column=c).value for c in range(1, 15))
    assert headers == LUCA_HEADERS
    assert ws1.max_row - 1 == 400
    assert ws2.max_row - 1 == 10
    assert ws1.cell(row=2, column=11).value == "MF"
    # Formül enjeksiyonu koruması
    assert ws1.cell(row=2, column=7).value == "'=Hareket 1"


def test_pipeline_marks_ingested_only_after_review_report(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stmt_path = tmp_path / "ekstre.csv"
    stmt_path.write_text(
        "Tarih;Açıklama;Borç;Alacak\n10.12.2026;POS Tahsilatı;2.500,00;0,00\n",
        encoding="utf-8-sig",
    )
    chart_path = tmp_path / "hesap_plani.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["Hesap Kodu", "Hesap Adı"])
    ws.append(["102.01.001", "Örnek Banka"])
    ws.append(["108.01.001", "POS Alacakları"])
    wb.save(chart_path)

    call_order: list[str] = []
    real_write_review = pipeline_mod.write_review_report
    real_mark = MemoryStore.mark_file_ingested

    def spy_write_review(*args, **kwargs):
        call_order.append("write_review_report")
        return real_write_review(*args, **kwargs)

    def spy_mark(self, *args, **kwargs):
        call_order.append("mark_file_ingested")
        return real_mark(self, *args, **kwargs)

    monkeypatch.setattr(pipeline_mod, "write_review_report", spy_write_review)
    monkeypatch.setattr(MemoryStore, "mark_file_ingested", spy_mark)

    ws_paths = WorkspacePaths.from_root(tmp_path)
    profile = load_profile("standard", workspace=ws_paths)
    result = pipeline_mod.run_statement_pipeline(
        statement_path=stmt_path,
        profile=profile,
        workspace=ws_paths,
        bank_account_code="102.01.001",
        chart_path=chart_path,
    )

    assert call_order == ["write_review_report", "mark_file_ingested"]
    assert ws_paths.accounts_cache_path.is_file()
    assert result.luca_output_path.is_file()
    assert result.review_report_path.is_file()
    rev_wb = load_workbook(result.review_report_path)
    assert "Inceleme_Raporu" in rev_wb.sheetnames

    # İkinci çalıştırmada ingested_files nedeniyle atlanmalı
    second = pipeline_mod.run_statement_pipeline(
        statement_path=stmt_path,
        profile=profile,
        workspace=ws_paths,
        bank_account_code="102.01.001",
    )
    assert second.skipped_already_ingested is True


def test_cli_auto_pwd_and_empty_bank_account_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    stmt = tmp_path / "banka.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar\n12.12.2026;EFT BSMV Ücreti;-15,00\n",
        encoding="utf-8-sig",
    )

    # Boş bank_account_code engellenmeli
    exit_empty = main(["--bank-account", "   "])
    assert exit_empty == 2

    exit_run_empty = main(["run", str(stmt), "-b", ""])
    assert exit_run_empty == 2

    # Parametresiz PWD akışı geçerli banka kodu ile çalışmalı
    exit_auto = main(["--bank-account", "102.01.001", "--no-llm"])
    assert exit_auto == 0
    assert any(p.name.endswith("_luca_fis.xlsx") for p in (tmp_path / "output").iterdir())
    assert any(p.name.endswith("_inceleme_raporu.xlsx") for p in (tmp_path / "output").iterdir())

    # profile-init, export, import alt komutları
    assert main(["profile-init", "ornekbank", "--base", "signed_amount", "-b", "102.01.002"]) == 0
    assert (tmp_path / "profiles" / "ornekbank.toml").is_file()

    export_file = tmp_path / "mem_export.json"
    assert main(["export", str(export_file)]) == 0
    assert export_file.is_file()
    assert main(["import", str(export_file)]) == 0


def test_cli_auto_detects_profile_and_respects_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import bank2luca.cli as cli_mod

    monkeypatch.chdir(tmp_path)
    garanti_path = tmp_path / "garanti.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["Tarih", "Açıklama", "Etiket", "Tutar", "Bakiye", "Dekont No"])
    ws.append(["10/03/2026", "Örnek Tahsilat", "HAVALE", 500.0, 500.0, "DEK-1"])
    wb.save(garanti_path)

    seen_profiles: list[str] = []
    real_run = cli_mod.run_statement_pipeline

    def spy_run(*args, **kwargs):
        seen_profiles.append(kwargs["profile"].name)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(cli_mod, "run_statement_pipeline", spy_run)

    # --profile verilmediğinde auto_discover.detect_statement_profile() sonucu kullanılmalı
    assert main(["--bank-account", "102.01.001", "--no-llm"]) == 0
    assert seen_profiles[-1] == "garanti_xlsx"

    # --profile açıkça verildiğinde kullanıcının seçtiği profil zorunlu kullanılmalı
    assert (
        main(["--bank-account", "102.01.001", "--profile", "signed_amount", "--force", "--no-llm"])
        == 0
    )
    assert seen_profiles[-1] == "signed_amount"
