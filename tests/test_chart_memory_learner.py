"""chart.py, memory.py ve journal_learner.py birim testleri."""

from __future__ import annotations

from pathlib import Path

from openpyxl import Workbook

from bank2luca.chart import ChartOfAccounts
from bank2luca.journal_learner import learn_from_journal_file
from bank2luca.memory import MemoryStore


def test_chart_load_cache_and_search(tmp_path: Path) -> None:
    chart_file = tmp_path / "hesap_plani.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["Hesap Kodu", "Hesap Adı", "Para Birimi"])
    ws.append(["102.01.001", "Örnek Banka TL Hesabı", "TRY"])
    ws.append(["320.01.001", "Örnek Tedarikçi A.Ş.", "TRY"])
    ws.append(["770.01.001", "Banka Komisyon Giderleri", "TRY"])
    wb.save(chart_file)

    chart = ChartOfAccounts.from_file(chart_file)
    assert len(chart) == 3
    assert chart.is_valid_code("102.01.001")
    assert not chart.is_valid_code("999.00.000")

    cache_path = tmp_path / "accounts_cache.json"
    chart.save_cache(cache_path)
    reloaded = ChartOfAccounts.load_cache(cache_path)
    assert len(reloaded) == 3
    hits = reloaded.search("komisyon")
    assert hits and hits[0].code == "770.01.001"


def test_memory_ingested_files_and_export_import(tmp_path: Path) -> None:
    sample_file = tmp_path / "ekstre.csv"
    sample_file.write_text("a;b\n1;2\n", encoding="utf-8")

    store = MemoryStore(tmp_path / "memory.json")
    store.learn("Örnek Tedarikçi Ödemesi", "320.01.001", direction="out", source="manual")
    assert not store.is_file_ingested(sample_file, kind="statement")
    store.mark_file_ingested(sample_file, kind="statement", row_count=1)
    assert store.is_file_ingested(sample_file, kind="statement")
    store.save()

    export_path = tmp_path / "export.json"
    store.export_to(export_path)

    target = MemoryStore(tmp_path / "target_memory.json")
    stats = target.import_from(export_path)
    assert stats["mappings"] == 1
    assert stats["ingested_files"] == 1
    decision = target.lookup("Örnek Tedarikçi Ödemesi", direction="out")
    assert decision is not None
    assert decision.account_code == "320.01.001"


def test_learn_from_edefter_xml(tmp_path: Path) -> None:
    xml_path = tmp_path / "yevmiye.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
            xmlns:gl-cor="http://www.xbrl.org/int/gl/cor/2006-10-25">
  <gl-cor:accountingEntries>
    <gl-cor:entryHeader>
      <gl-cor:entryNumber>101</gl-cor:entryNumber>
      <gl-cor:enteredDate>2026-12-05</gl-cor:enteredDate>
      <gl-cor:entryComment>Alfa Yazılım Aylık Fatura Ödemesi</gl-cor:entryComment>
      <gl-cor:entryDetail>
        <gl-cor:account>
          <gl-cor:accountMainID>320.01.010</gl-cor:accountMainID>
          <gl-cor:accountMainDescription>Alfa Yazılım</gl-cor:accountMainDescription>
        </gl-cor:account>
        <gl-cor:amount>5000.00</gl-cor:amount>
        <gl-cor:debitCreditCode>D</gl-cor:debitCreditCode>
      </gl-cor:entryDetail>
      <gl-cor:entryDetail>
        <gl-cor:account>
          <gl-cor:accountMainID>102.01.001</gl-cor:accountMainID>
          <gl-cor:accountMainDescription>Örnek Banka</gl-cor:accountMainDescription>
        </gl-cor:account>
        <gl-cor:amount>5000.00</gl-cor:amount>
        <gl-cor:debitCreditCode>C</gl-cor:debitCreditCode>
      </gl-cor:entryDetail>
    </gl-cor:entryHeader>
  </gl-cor:accountingEntries>
</xbrli:xbrl>
""",
        encoding="utf-8",
    )

    memory = MemoryStore()
    first = learn_from_journal_file(xml_path, memory)
    assert not first["skipped"]
    assert first["learned"] == 1
    assert memory.is_file_ingested(xml_path, kind="edefter_xml")

    decision = memory.lookup("Alfa Yazılım Aylık Fatura Ödemesi", direction="out")
    assert decision is not None
    assert decision.account_code == "320.01.010"

    second = learn_from_journal_file(xml_path, memory)
    assert second["skipped"] is True


def test_learn_from_luca_yevmiye_xlsx(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "luca_yevmiye.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["Fiş No", "Fiş Tarihi", "Hesap Kodu", "Hesap Adı", "Açıklama", "Borç", "Alacak"])
    ws.append(["1", "01.12.2026", "102.01.001", "Banka", "Beta Müşteri Tahsilat", 12000, 0])
    ws.append(["1", "01.12.2026", "120.01.005", "Beta Ltd", "Beta Müşteri Tahsilat", 0, 12000])
    wb.save(xlsx_path)

    memory = MemoryStore()
    result = learn_from_journal_file(xlsx_path, memory)
    assert result["learned"] == 1
    dec = memory.lookup("Beta Müşteri Tahsilat", direction="in")
    assert dec is not None
    assert dec.account_code == "120.01.005"
