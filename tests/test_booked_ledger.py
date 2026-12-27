"""Defterde kayıtlı (`booked_ledger`) 102 hareketleri ön-eleme testleri."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from openpyxl import Workbook, load_workbook

from bank2luca.auto_discover import discover_directory
from bank2luca.booked_ledger import BookedEntry, BookedLedgerIndex
from bank2luca.chart import ChartOfAccounts
from bank2luca.cli import main
from bank2luca.llm_client import OllamaClient
from bank2luca.models import AccountInfo, StatementRow
from bank2luca.pipeline import run_statement_pipeline
from bank2luca.workspace import WorkspacePaths, load_profile


def _write_yevmiye_xlsx(path: Path, rows: list[list[object]]) -> None:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["ORNEK FIRMA A.S."])
    ws.append(["YEVMİYE DEFTERİ"])
    ws.append(["Fiş No", "Tarih", "Hesap Kodu", "Hesap Adı", "Açıklama", "Borç", "Alacak"])
    for row in rows:
        ws.append(row)
    wb.save(path)


def test_multiset_counter_consumes_exact_duplicate_count(tmp_path: Path) -> None:
    """(a) Defterde 3 adet 100.000 TL varsa, ekstredeki 5 adetten tam 3'ü atlanır."""
    yevmiye = tmp_path / "yevmiye_defteri_2026.xlsx"
    _write_yevmiye_xlsx(
        yevmiye,
        [
            ["F-001", "10.08.2026", "102.01.0001", "Banka A", "Tahsilat 1", 100000.0, 0.0],
            ["F-002", "10.08.2026", "102.01.0001", "Banka A", "Tahsilat 2", 100000.0, 0.0],
            ["F-003", "10.08.2026", "102.01.0001", "Banka A", "Tahsilat 3", 100000.0, 0.0],
        ],
    )
    ledger = BookedLedgerIndex.from_files(journal_files=[yevmiye])
    assert len(ledger) == 3

    matched_nos: list[str] = []
    remaining = 0
    for idx in range(1, 6):
        row = StatementRow(
            row_index=idx,
            txn_date=date(2026, 8, 10),
            description=f"Tahsilat {idx}",
            amount=Decimal("100000.00"),
            direction="in",
            currency="TRY",
        )
        hit = ledger.consume("102.01.0001", row)
        if hit is not None:
            matched_nos.append(hit.entry_no)
        else:
            remaining += 1

    assert matched_nos == ["F-001", "F-002", "F-003"]
    assert remaining == 2
    assert len(ledger) == 0


def test_booked_ledger_isolates_bank_accounts() -> None:
    """(b) 102.01.0001 kaydı 102.02.0001 ekstresindeki aynı tarih/tutarlı satırı atlamaz."""
    ledger = BookedLedgerIndex()
    ledger.add_entry(
        BookedEntry(
            account_code="102.01.0001",
            entry_date=date(2026, 8, 12),
            direction="in",
            amount_tl=Decimal("50000.00"),
            entry_no="F-100",
            source_file="yevmiye.xlsx",
        )
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 12),
        description="Gelen havale",
        amount=Decimal("50000.00"),
        direction="in",
        currency="TRY",
    )
    assert ledger.consume("102.02.0001", row) is None
    assert len(ledger) == 1
    assert ledger.consume("102.01.0001", row) is not None
    assert len(ledger) == 0


def test_booked_rows_skip_llm_and_luca_but_appear_in_review(tmp_path: Path) -> None:
    """(c) Defterde mevcut satır LLM'e gitmez (0 çağrı), Luca XLSX'e yazılmaz, incelemede olur."""
    llm_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_hits
        if request.url.path == "/api/chat":
            llm_hits += 1
            return httpx.Response(
                200,
                json={
                    "prompt_eval_count": 50,
                    "eval_count": 10,
                    "message": {
                        "content": json.dumps(
                            {
                                "account_code": "120.01.001",
                                "confidence": 0.9,
                                "reason": "Sentetik LLM",
                            }
                        )
                    },
                },
            )
        return httpx.Response(404)

    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.0001", name="Banka A", currency="TRY"),
            AccountInfo(code="120.01.001", name="ALFA LTD.", currency="TRY"),
        ]
    )
    chart.save_cache(ws.accounts_cache_path)

    ledger = BookedLedgerIndex()
    ledger.add_entry(
        BookedEntry(
            account_code="102.01.0001",
            entry_date=date(2026, 8, 15),
            direction="in",
            amount_tl=Decimal("12500.00"),
            entry_no="00421",
            source_file="yevmiye.xlsx",
        )
    )
    stmt = tmp_path / "ekstre.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "15.08.2026;Bilinmeyen Tahsilat 1;12.500,00",
                "16.08.2026;ALFA Tahsilat 2;3.000,00",
            ]
        ),
        encoding="utf-8-sig",
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        llm = OllamaClient(model="gemma4:e4b", client=client)
        result = run_statement_pipeline(
            statement_path=stmt,
            profile=load_profile("signed_amount", workspace=ws),
            workspace=ws,
            bank_account_code="102.01.0001",
            llm_client=llm,
            booked_ledger=ledger,
        )

    assert result.skipped_booked_count == 1
    assert llm_hits == 1  # Yalnızca defterde olmayan 2. satır LLM'e gitti
    assert result.voucher_line_count == 2  # Yalnızca 2. satır Luca'ya yazıldı

    review_wb = load_workbook(result.review_report_path)
    review_ws = review_wb["Inceleme_Raporu"]
    row_sources = {
        review_ws.cell(row=r, column=1).value: (
            review_ws.cell(row=r, column=10).value,
            review_ws.cell(row=r, column=13).value,
        )
        for r in range(2, review_ws.max_row + 1)
    }
    assert row_sources[1][0] == "booked"
    assert "Güncel defterde mevcut" in str(row_sources[1][1])
    assert "00421" in str(row_sources[1][1])
    assert row_sources[2][0] == "llm"


def test_include_booked_flag_processes_already_booked_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(d) `--include-booked` verildiğinde defterde mevcut satırlar da işlenir."""
    _write_yevmiye_xlsx(
        tmp_path / "yevmiye_defteri_2026.xlsx",
        [
            ["F-777", "10.08.2026", "102.01.0001", "Banka A", "Ornek Islem", 1000.0, 0.0],
        ],
    )
    stmt = tmp_path / "banka.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar\n10.08.2026;Ornek Islem;1.000,00\n",
        encoding="utf-8-sig",
    )
    monkeypatch.chdir(tmp_path)

    # Varsayılan: 1 satır defterde mevcut -> atlanır
    rc1 = main(["--bank-account", "102.01.0001", "--no-llm", "--dry-run"])
    out1 = capsys.readouterr().out
    assert rc1 == 0
    assert "Defterde Mevcut (Atlanan)" in out1

    # --include-booked: satır atlanmaz, normal akışa girer
    rc2 = main(["--bank-account", "102.01.0001", "--no-llm", "--dry-run", "--include-booked"])
    out2 = capsys.readouterr().out
    assert rc2 == 0
    assert "Defterde Mevcut (Atlanan)" not in out2


def test_luca_102_muavin_discovery_and_prefilter(tmp_path: Path) -> None:
    """(e) Sentetik Luca 102 Muavin XLSX keşfedilir ve defter ön-elemesinde kullanılır."""
    muavin_path = tmp_path / "luca_102_muavin_agustos.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["ORNEK FIRMA A.S."])
    ws.append(["102.05.0003 - Ornek Banka TRY"])
    ws.append(["Tarih", "Fiş No", "Açıklama", "Borç", "Alacak"])
    ws.append(["20.08.2026", "M-009", "Müşteri tahsilatı", 7500.0, 0.0])
    wb.save(muavin_path)

    discovered = discover_directory(tmp_path)
    assert discovered.muavins == [muavin_path]

    ledger = BookedLedgerIndex.from_files(muavin_files=discovered.muavins)
    assert len(ledger) == 1

    hit = ledger.consume(
        "102.05.0003",
        StatementRow(
            row_index=1,
            txn_date=date(2026, 8, 20),
            description="Müşteri tahsilatı",
            amount=Decimal("7500.00"),
            direction="in",
            currency="TRY",
        ),
    )
    assert hit is not None
    assert hit.entry_no == "M-009"
    assert hit.source_file == "luca_102_muavin_agustos.xlsx"


def test_booked_ledger_dedups_across_priority_tiers_and_skips_totals(tmp_path: Path) -> None:
    """`e-Defter > Yevmiye > Muavin` aynı ay için çift saymaz; `GENEL TOPLAM`/`DEVİR` elenir."""
    xml_path = tmp_path / "0000000000-202608-Y-000001.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<edefter:defter xmlns:edefter="http://www.edefter.gov.tr"
                xmlns:gl-cor="http://www.xbrl.org/int/gl/cor/2006-10-25">
  <gl-cor:accountingEntries>
    <gl-cor:entryHeader>
      <gl-cor:entryNumber>1</gl-cor:entryNumber>
      <gl-cor:enteredDate>2026-08-10</gl-cor:enteredDate>
      <gl-cor:entryDetail>
        <gl-cor:account><gl-cor:accountSubID>102.01.0001</gl-cor:accountSubID></gl-cor:account>
        <gl-cor:amount>10000.00</gl-cor:amount>
        <gl-cor:debitCreditCode>D</gl-cor:debitCreditCode>
      </gl-cor:entryDetail>
    </gl-cor:entryHeader>
  </gl-cor:accountingEntries>
</edefter:defter>
""",
        encoding="utf-8",
    )
    yevmiye_path = tmp_path / "yevmiye_defteri_2026.xlsx"
    _write_yevmiye_xlsx(
        yevmiye_path,
        [
            ["1", "10.08.2026", "102.01.0001", "Banka A", "Agustos (cakisan)", 10000.0, 0.0],
            ["2", "15.10.2026", "102.01.0001", "Banka A", "Ekim (yeni)", 5000.0, 0.0],
        ],
    )
    muavin_path = tmp_path / "luca_102_muavin.xlsx"
    mwb = Workbook()
    mws = mwb.active
    assert mws is not None
    mws.append(["102.01.0001 - Banka A"])
    mws.append(["Tarih", "Fiş No", "Açıklama", "Borç", "Alacak"])
    mws.append(["01.10.2026", "", "DEVİR BAKİYESİ", 50000.0, 0.0])
    mws.append(["15.10.2026", "2", "Ekim (cakisan)", 5000.0, 0.0])
    mws.append(["31.10.2026", "", "GENEL TOPLAM", 55000.0, 0.0])
    mws.append(["05.11.2026", "3", "Kasim (yeni)", 2500.0, 0.0])
    mwb.save(muavin_path)

    ledger = BookedLedgerIndex.from_files(
        journal_files=[xml_path, yevmiye_path],
        muavin_files=[muavin_path],
    )
    # Tam 3 kayıt olmalı: Ağustos (e-Defter) + Ekim (Yevmiye) + Kasım (Muavin).
    assert len(ledger) == 3
