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
    validate_voucher_balance,
    write_luca_workbook,
)
from bank2luca.memory import MemoryStore
from bank2luca.models import MatchDecision, StatementRow, VoucherLine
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


def test_cli_dry_run_auto_and_run_write_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)

    xml_path = tmp_path / "0000000000-202612-Y-000001.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
            xmlns:gl-cor="http://www.xbrl.org/int/gl/cor/2006-10-25">
  <gl-cor:accountingEntries>
    <gl-cor:entryHeader>
      <gl-cor:entryNumber>1</gl-cor:entryNumber>
      <gl-cor:enteredDate>2026-12-05</gl-cor:enteredDate>
      <gl-cor:entryComment>Omega Danışmanlık Ödemesi</gl-cor:entryComment>
      <gl-cor:entryDetail>
        <gl-cor:account>
          <gl-cor:accountMainID>320.05.001</gl-cor:accountMainID>
          <gl-cor:accountMainDescription>Omega Danışmanlık</gl-cor:accountMainDescription>
        </gl-cor:account>
        <gl-cor:amount>1000.00</gl-cor:amount>
        <gl-cor:debitCreditCode>D</gl-cor:debitCreditCode>
      </gl-cor:entryDetail>
      <gl-cor:entryDetail>
        <gl-cor:account>
          <gl-cor:accountMainID>102.01.001</gl-cor:accountMainID>
          <gl-cor:accountMainDescription>Örnek Banka</gl-cor:accountMainDescription>
        </gl-cor:account>
        <gl-cor:amount>1000.00</gl-cor:amount>
        <gl-cor:debitCreditCode>C</gl-cor:debitCreditCode>
      </gl-cor:entryDetail>
    </gl-cor:entryHeader>
  </gl-cor:accountingEntries>
</xbrli:xbrl>
""",
        encoding="utf-8",
    )

    chart_path = tmp_path / "mizan.xlsx"
    cwb = Workbook()
    cws = cwb.active
    assert cws is not None
    cws.append(["Hesap Kodu", "Hesap Adı"])
    cws.append(["102.01.001", "Örnek Banka"])
    cws.append(["770.02.005", "Banka Masraf ve Komisyon"])
    cwb.save(chart_path)

    stmt = tmp_path / "banka.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "12.12.2026;EFT BSMV Ücreti;-15,00",
                "13.12.2026;Omega Danışmanlık Ödemesi;-1.000,00",
                "14.12.2026;Bilinmeyen Hareket;250,00",
            ]
        ),
        encoding="utf-8-sig",
    )

    before = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))

    # 1) Üst seviye auto akışı --dry-run
    exit_auto = main(["--bank-account", "102.01.001", "--no-llm", "--dry-run"])
    out_auto = capsys.readouterr().out
    assert exit_auto == 0
    assert "DRY-RUN" in out_auto
    assert "CACHE:1" in out_auto
    assert "RULE:1" in out_auto
    assert "FALLBACK:1" in out_auto
    assert "Dry-run tamamlandı; diske hiçbir dosya yazılmadı." in out_auto

    # 2) run alt komutu --dry-run
    exit_run = main(
        ["run", str(stmt), "-b", "102.01.001", "-c", str(chart_path), "--no-llm", "--dry-run"]
    )
    out_run = capsys.readouterr().out
    assert exit_run == 0
    assert "DRY-RUN" in out_run
    assert "RULE:1" in out_run
    assert "Dry-run tamamlandı; diske hiçbir dosya yazılmadı." in out_run

    after = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))
    assert after == before
    assert not (tmp_path / ".bank2luca").exists()
    assert not (tmp_path / "data").exists()
    assert not (tmp_path / "output").exists()


def test_fx_conversion_missing_rate_review_and_balance_check(tmp_path: Path) -> None:
    dummy = MatchDecision(account_code="320.01.001", source="rule", confidence=0.9, reason="test")
    eur_with_rate = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 15),
        description="EUR Ödeme Döviz Satış Kur: 40,50",
        amount=Decimal("-100.00"),
        direction="out",
        currency="EUR",
        exchange_rate=Decimal("40.50"),
    )
    eur_no_rate = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 16),
        description="Kursuz USD Tahsilat",
        amount=Decimal("200.00"),
        direction="in",
        currency="USD",
        exchange_rate=None,
    )

    lines = build_voucher_lines(
        [(eur_with_rate, dummy), (eur_no_rate, dummy)],
        bank_account_code="102.01.001",
    )
    validate_voucher_balance(lines)
    eur_bank, eur_counter, usd_bank, usd_counter = lines
    assert eur_bank.credit == Decimal("4050.00")
    assert eur_counter.debit == Decimal("4050.00")
    assert eur_bank.fx_amount == Decimal("100.00")
    assert usd_bank.debit == Decimal("0.00")
    assert usd_counter.credit == Decimal("0.00")
    assert usd_bank.fx_amount == Decimal("200.00")

    # Dengesiz fiş doğrulaması ValueError fırlatmalı
    imbalanced = [
        VoucherLine(
            voucher_no="BNK-1",
            voucher_date=date(2026, 12, 1),
            voucher_description="Test",
            account_code="102.01.001",
            document_no="1",
            document_date=date(2026, 12, 1),
            line_description="Test",
            debit=Decimal("100.00"),
            credit=Decimal("0.00"),
        ),
        VoucherLine(
            voucher_no="BNK-1",
            voucher_date=date(2026, 12, 1),
            voucher_description="Test",
            account_code="320.01.001",
            document_no="1",
            document_date=date(2026, 12, 1),
            line_description="Test",
            debit=Decimal("0.00"),
            credit=Decimal("99.99"),
        ),
    ]
    with pytest.raises(ValueError, match="dengesiz"):
        validate_voucher_balance(imbalanced)

    # Pipeline içinde kursuz döviz satırı review_required=True işaretlenmeli
    stmt = tmp_path / "doviz.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar;Para Birimi\n16.12.2026;EFT BSMV Ücreti;-10,00;EUR\n",
        encoding="utf-8-sig",
    )
    ws_paths = WorkspacePaths.from_root(tmp_path)
    result = pipeline_mod.run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.001",
    )
    assert result.review_count == 1
    rev_wb = load_workbook(result.review_report_path)
    rev_ws = rev_wb["Inceleme_Raporu"]
    assert rev_ws.cell(row=2, column=12).value == "EVET"
    assert "Döviz kuru eksik — TL çevrimi yapılamadı" in str(rev_ws.cell(row=2, column=13).value)
