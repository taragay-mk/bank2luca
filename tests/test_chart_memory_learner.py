"""chart.py, memory.py ve journal_learner.py birim testleri."""

from __future__ import annotations

import io
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook

from bank2luca.chart import ChartOfAccounts
from bank2luca.journal_learner import (
    learn_from_journal_file,
    read_edefter_xml_bytes,
    read_edefter_zip,
)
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


def test_learn_from_edefter_zip_reads_only_yevmiye_and_skips_reingest(tmp_path: Path) -> None:
    yevmiye_xml = """<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
            xmlns:gl-cor="http://www.xbrl.org/int/gl/cor/2006-10-25">
  <gl-cor:accountingEntries>
    <gl-cor:entryHeader>
      <gl-cor:entryNumber>201</gl-cor:entryNumber>
      <gl-cor:enteredDate>2026-12-10</gl-cor:enteredDate>
      <gl-cor:entryComment>Gama Lojistik Fatura Ödemesi</gl-cor:entryComment>
      <gl-cor:entryDetail>
        <gl-cor:account>
          <gl-cor:accountMainID>320.02.001</gl-cor:accountMainID>
          <gl-cor:accountMainDescription>Gama Lojistik</gl-cor:accountMainDescription>
        </gl-cor:account>
        <gl-cor:amount>2500.00</gl-cor:amount>
        <gl-cor:debitCreditCode>D</gl-cor:debitCreditCode>
      </gl-cor:entryDetail>
      <gl-cor:entryDetail>
        <gl-cor:account>
          <gl-cor:accountMainID>102.01.001</gl-cor:accountMainID>
          <gl-cor:accountMainDescription>Örnek Banka</gl-cor:accountMainDescription>
        </gl-cor:account>
        <gl-cor:amount>2500.00</gl-cor:amount>
        <gl-cor:debitCreditCode>C</gl-cor:debitCreditCode>
      </gl-cor:entryDetail>
    </gl-cor:entryHeader>
  </gl-cor:accountingEntries>
</xbrli:xbrl>
""".encode()

    # Kebir ve Berat XML dosyaları yanlışlıkla okunmamalı
    kebir_xml = yevmiye_xml.replace(b"Gama Lojistik", b"YANLIS KEBIR")
    berat_xml = yevmiye_xml.replace(b"Gama Lojistik", b"YANLIS BERAT")

    nested_buf = io.BytesIO()
    with zipfile.ZipFile(nested_buf, "w") as nested_zf:
        nested_zf.writestr(
            "0000000000-202612-Y-000002.xml",
            yevmiye_xml.replace(b"Gama Lojistik", b"Delta Kargo"),
        )

    zip_path = tmp_path / "202612_edefter.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("0000000000-202612-Y-000001.xml", yevmiye_xml)
        zf.writestr("0000000000-202612-K-000001.xml", kebir_xml)
        zf.writestr("0000000000-202612-YB-000001.xml", berat_xml)
        zf.writestr("0000000000-202612-KB-000001.xml", berat_xml)
        zf.writestr("ic_paket.zip", nested_buf.getvalue())

    entries = read_edefter_zip(zip_path)
    descriptions = " ".join(e.description for e in entries)
    assert "Gama Lojistik" in descriptions
    assert "Delta Kargo" in descriptions
    assert "YANLIS KEBIR" not in descriptions
    assert "YANLIS BERAT" not in descriptions

    memory = MemoryStore()
    first = learn_from_journal_file(zip_path, memory)
    assert first["kind"] == "edefter_zip"
    assert first["skipped"] is False
    assert first["learned"] == 2
    assert memory.is_file_ingested(zip_path, kind="edefter_zip")

    dec = memory.lookup("Gama Lojistik Fatura Ödemesi", direction="out")
    assert dec is not None
    assert dec.account_code == "320.02.001"

    second = learn_from_journal_file(zip_path, memory)
    assert second["skipped"] is True


def test_read_edefter_xml_bytes_prefers_account_sub_and_handles_namespaces() -> None:
    xml_data = b"""<?xml version="1.0" encoding="UTF-8"?>
<root xmlns:alt-cor="http://example.invalid/gl/cor/custom"
      xmlns:alt-bus="http://example.invalid/gl/bus/custom">
  <alt-cor:accountingEntries>
    <alt-cor:entryHeader>
      <alt-cor:entryNumber>555</alt-cor:entryNumber>
      <alt-cor:entryComment>Genel Fis Aciklamasi</alt-cor:entryComment>
      <alt-cor:entryDetail>
        <alt-cor:account>
          <alt-cor:accountMainID>320</alt-cor:accountMainID>
          <alt-cor:accountMainDescription>Saticilar Kebir</alt-cor:accountMainDescription>
          <alt-cor:accountSub>
            <alt-cor:accountSubID>320.09.0042</alt-cor:accountSubID>
            <alt-cor:accountSubDescription>Epsilon Tedarik A.S.</alt-cor:accountSubDescription>
          </alt-cor:accountSub>
        </alt-cor:account>
        <alt-cor:amount>4200.50</alt-cor:amount>
        <alt-cor:debitCreditCode>B</alt-cor:debitCreditCode>
        <alt-cor:postingDate>2026-11-18</alt-cor:postingDate>
        <alt-cor:detailComment>Epsilon Fatura Odemesi</alt-cor:detailComment>
      </alt-cor:entryDetail>
      <alt-cor:entryDetail>
        <alt-cor:account>
          <alt-cor:accountMainID>102</alt-cor:accountMainID>
          <alt-cor:accountMainDescription>Bankalar Kebir</alt-cor:accountMainDescription>
          <alt-cor:accountSub>
            <alt-cor:accountSubID>102.06.0003</alt-cor:accountSubID>
            <alt-cor:accountSubDescription>Ornek Banka TL</alt-cor:accountSubDescription>
          </alt-cor:accountSub>
        </alt-cor:account>
        <alt-cor:amount>4200.50</alt-cor:amount>
        <alt-cor:debitCreditCode>C</alt-cor:debitCreditCode>
        <alt-cor:postingDate>2026-11-18</alt-cor:postingDate>
      </alt-cor:entryDetail>
    </alt-cor:entryHeader>
  </alt-cor:accountingEntries>
</root>
"""
    entries = read_edefter_xml_bytes(xml_data)
    assert len(entries) == 2

    supplier, bank = entries
    assert supplier.account_code == "320.09.0042"
    assert supplier.account_name == "Epsilon Tedarik A.S."
    assert supplier.debit == Decimal("4200.50")
    assert supplier.credit == Decimal("0.00")
    assert supplier.description == "Epsilon Fatura Odemesi"
    assert supplier.entry_date == date(2026, 11, 18)
    assert supplier.counterpart_codes == ("102.06.0003",)

    assert bank.account_code == "102.06.0003"
    assert bank.account_name == "Ornek Banka TL"
    assert bank.debit == Decimal("0.00")
    assert bank.credit == Decimal("4200.50")
    assert bank.description == "Genel Fis Aciklamasi"
    assert bank.counterpart_codes == ("320.09.0042",)

    memory = MemoryStore()
    assert memory.learn(supplier.description, supplier.account_code, direction="out") is not None
    dec = memory.lookup("Epsilon Fatura Odemesi", direction="out")
    assert dec is not None
    assert dec.account_code == "320.09.0042"


def test_is_yevmiye_xml_member_rejects_renamed_defter_without_entries() -> None:
    from bank2luca.journal_learner import is_yevmiye_xml_member

    berat_like = b'<edefter:defter xmlns:edefter="http://www.edefter.gov.tr"/>'
    assert is_yevmiye_xml_member("yeniden_adlandirilmis.xml", berat_like) is False
    assert is_yevmiye_xml_member("0000000000-202612-K-000001.xml", berat_like) is False
    assert (
        is_yevmiye_xml_member("yevmiye.xml", b"<gl-cor:accountingEntries><gl-cor:entryHeader/>")
        is True
    )
