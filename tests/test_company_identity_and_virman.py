"""Şirket kimliği, yabancı şirket koruması, kendi-hesabına virman ve kalıcı 102 öğrenme."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

from bank2luca.auto_discover import discover_directory
from bank2luca.chart import (
    ChartOfAccounts,
    extract_statement_bank_cache_key,
    match_bank_account_candidates,
)
from bank2luca.cli import main
from bank2luca.company_identity import detect_active_company, find_foreign_company_statements
from bank2luca.llm_client import build_system_prompt
from bank2luca.memory import MemoryStore
from bank2luca.models import AccountInfo, MatchDecision, StatementRow
from bank2luca.pipeline import _validate_post_llm_decision
from bank2luca.rules_engine import match_self_company_virman
from bank2luca.workspace import WorkspacePaths


def _write_luca_mizan(path: Path, company_name: str, accounts: list[tuple[str, str]]) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append([company_name])
    ws.append(["MİZAN"])
    ws.append(["HESAP KODU", "HESAP ADI", "BORÇ", "ALACAK"])
    for code, name in accounts:
        ws.append([code, name, 100.0, 0.0])
    wb.save(path)


def _write_basic_statement_csv(path: Path, owner_line: str, rows: list[str]) -> None:
    content = "\n".join(
        [
            f"Sayın;{owner_line}",
            "Tarih;Açıklama;Tutar;Bakiye",
            *rows,
        ]
    )
    path.write_text(content, encoding="utf-8-sig")


def test_detect_active_company_and_table_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(a) Mizan/e-Defter'den şirket unvanı çıkarılır ve Keşfedilen Dosyalar başlığında görünür."""
    company = "ORNEK METALURJI LOJISTIK A.S."
    _write_luca_mizan(
        tmp_path / "mizan.xlsx",
        company,
        [("102.01.001", "Ornek Bank TRY")],
    )
    xml_path = tmp_path / "1234567890-202608-Y-000001.xml"
    xml_path.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<edefter:defter xmlns:edefter="http://www.edefter.gov.tr"
                xmlns:gl-cor="http://www.xbrl.org/int/gl/cor/2006-10-25"
                xmlns:gl-bus="http://www.xbrl.org/int/gl/bus/2006-10-25">
  <gl-bus:EntityInformation>
    <gl-bus:entityName>ORNEK METALURJI LOJISTIK ANONIM SIRKETI</gl-bus:entityName>
    <gl-bus:uniqueID>1234567890</gl-bus:uniqueID>
  </gl-bus:EntityInformation>
  <gl-cor:accountingEntries>
    <gl-cor:entryHeader>
      <gl-cor:entryDetail>
        <gl-cor:account><gl-cor:accountMainID>102</gl-cor:accountMainID></gl-cor:account>
      </gl-cor:entryDetail>
    </gl-cor:entryHeader>
  </gl-cor:accountingEntries>
</edefter:defter>
""",
        encoding="utf-8",
    )

    discovered = discover_directory(tmp_path)
    identity = detect_active_company(discovered)
    assert identity is not None
    assert identity.source == "edefter_xml"
    assert identity.vkn == "1234567890"
    assert "ORNEK METALURJI LOJISTIK" in identity.name

    monkeypatch.chdir(tmp_path)
    code = main(["--dry-run", "--no-llm", "--no-tcmb"])
    assert code == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "Keşfedilen Dosyalar — ORNEK METALURJI LOJISTIK" in out


def test_foreign_company_statement_triggers_warning_and_skip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(b) Farklı şirkete ait sentetik ekstre tespit edilince uyarır ve dry-run'da atlar."""
    _write_luca_mizan(
        tmp_path / "mizan.xlsx",
        "ORNEK METALURJI LOJISTIK A.S.",
        [("102.01.001", "Vakifbank TRY 111111")],
    )
    own_stmt = tmp_path / "vakifbank_kendi.csv"
    foreign_stmt = tmp_path / "vakifbank_yabanci.csv"
    _write_basic_statement_csv(
        own_stmt,
        "ORNEK METALURJI LOJISTIK ANONIM SIRKETI",
        ["05.08.2026;Test havale;1.000,00;1.000,00"],
    )
    _write_basic_statement_csv(
        foreign_stmt,
        "BASKA DIS TICARET LIMITED SIRKETI",
        ["05.08.2026;Yabanci hareket;500,00;500,00"],
    )

    discovered = discover_directory(tmp_path)
    identity = detect_active_company(discovered)
    foreign = find_foreign_company_statements(discovered.statements, identity)
    assert len(foreign) == 1
    assert foreign[0][0] == foreign_stmt
    assert "BASKA DIS TICARET" in foreign[0][1]

    monkeypatch.chdir(tmp_path)
    code = main(["--dry-run", "--no-llm", "--no-tcmb"])
    assert code == 0
    out = capsys.readouterr().out
    assert "Farklı şirkete ait görünen dosyalar bulundu" in out
    assert "vakifbank_yabanci.csv" in out


def test_self_company_virman_never_maps_to_similar_cari() -> None:
    """(c) A.Ş./ANONİM ŞİRKETİ farkıyla kendi virmanımız 120.* benzer cariye asla gitmez."""
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Isbank TRY", currency="TRY"),
            AccountInfo(code="102.02.001", name="Vakifbank TRY", currency="TRY"),
            AccountInfo(code="120.01.001", name="DENIZ LOJISTIK A.S.", currency="TRY"),
        ]
    )
    # 1) Gönd. Bank. Kodu= 15 -> VakıfBank 102.02.001
    row_with_bank_code = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 10),
        description=(
            "ORNEK METALURJI LOJISTIK ANONIM SIRKETI hesabından gelen FAST Gönd. Bank. Kodu= 15"
        ),
        amount=Decimal("25000.00"),
        direction="in",
        currency="TRY",
    )
    dec_matched = match_self_company_virman(
        row_with_bank_code,
        chart,
        own_company_name="ORNEK METALURJI LOJISTIK A.S.",
        bank_account_code="102.01.001",
    )
    assert dec_matched is not None
    assert dec_matched.account_code == "102.02.001"
    assert dec_matched.review_required is False

    # 2) Kanıt (a/b/c) yoksa 999.99.999'a zorlamaz -> None döner (normal akışa bırakır)
    row_ambig = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 10),
        description="ORNEK METALURJI LOJISTIK ANONIM SIRKETI transferi",
        amount=Decimal("10000.00"),
        direction="in",
        currency="TRY",
    )
    dec_ambig = match_self_company_virman(
        row_ambig,
        chart,
        own_company_name="ORNEK METALURJI LOJISTIK A.S.",
        bank_account_code="102.01.001",
    )
    assert dec_ambig is None

    # 3) Explicit virman ibaresi + TCMB banka kodu -> 102.02.001
    row_explicit = StatementRow(
        row_index=3,
        txn_date=date(2026, 8, 10),
        description="ORNEK METALURJI LOJISTIK A.S. virman Gönd. Bank. Kodu= 15",
        amount=Decimal("10000.00"),
        direction="in",
        currency="TRY",
    )
    dec_explicit = match_self_company_virman(
        row_explicit,
        chart,
        own_company_name="ORNEK METALURJI LOJISTIK A.S.",
        bank_account_code="102.01.001",
    )
    assert dec_explicit is not None
    assert dec_explicit.account_code == "102.02.001"


def test_isbank_usd_auto_match_and_persistent_bank_map(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(d) Uzun hesap no son 3 hane + USD otomatik eşleşir, bank_map'e yazılır ve 2.de sorulmaz."""
    chart_accounts = [
        ("102.01.1001", "Isbank Sube TRY 205"),
        ("102.01.1002", "Isbank Sube Usd 614"),
    ]
    _write_luca_mizan(tmp_path / "mizan.xlsx", "ORNEK METALURJI A.S.", chart_accounts)
    stmt_path = tmp_path / "isbank_usd_98760091614.csv"
    stmt_path.write_text(
        "Sayın;ORNEK METALURJI A.S.\n"
        "Hesap No;98760091614\n"
        "Para Birimi;USD\n"
        "Tarih;Açıklama;Tutar;Bakiye\n"
        "05.08.2026;Test tahsilat;100,00;100,00\n",
        encoding="utf-8-sig",
    )

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.1001", name="Isbank Sube TRY 205", currency="TRY"),
            AccountInfo(
                code="102.01.1002",
                name="Isbank Sube Usd 614",
                currency="USD",
                currency_explicit=True,
            ),
        ]
    )
    auto_match, _ = match_bank_account_candidates(stmt_path, chart)
    assert auto_match is not None
    assert auto_match.code == "102.01.1002"

    # 1. çalıştırma -> kalıcı bank_map'e yazılır ve yeni eşleşme özeti basılır
    monkeypatch.chdir(tmp_path)
    code1 = main(["--no-llm", "--no-tcmb", "--force"])
    assert code1 == 0
    out1 = capsys.readouterr().out
    assert "yeni eşleştirilen 102 hesapları" in out1
    assert "102.01.1002" in out1

    ws = WorkspacePaths.from_root(tmp_path)
    memory = MemoryStore.load(ws.memory_path)
    cache_key = extract_statement_bank_cache_key(stmt_path)
    assert memory.lookup_bank_account(cache_key) == "102.01.1002"

    # 2. çalıştırma -> cache'ten doğrudan seçilir, "yeni eşleştirilen" tekrar basılmaz
    code2 = main(["--no-llm", "--no-tcmb", "--force"])
    assert code2 == 0
    out2 = capsys.readouterr().out
    assert "Otomatik 102 eşleşmesi" in out2
    assert "yeni eşleştirilen 102 hesapları" not in out2


def test_post_llm_guard_rejects_cari_on_self_company_virman() -> None:
    """(e) Post-LLM filtresi kendi şirketimiz kaynaklı virman için 120.* önerisini reddeder."""
    own_company = "ORNEK METALURJI LOJISTIK A.S."
    prompt = build_system_prompt(own_company)
    assert own_company in prompt
    assert "şirket içi virmandır" in prompt

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Isbank TRY", currency="TRY"),
            AccountInfo(code="120.01.009", name="BASKA LOJISTIK A.S.", currency="TRY"),
        ]
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 12),
        description="ORNEK METALURJI LOJISTIK ANONIM SIRKETI gelen transfer",
        amount=Decimal("5000.00"),
        direction="in",
        currency="TRY",
    )
    hallucinated = MatchDecision(
        account_code="120.01.009",
        account_name="BASKA LOJISTIK A.S.",
        source="llm",
        confidence=0.65,
        reason="Lojistik kelimesi benziyor",
    )
    assert (
        _validate_post_llm_decision(
            row,
            hallucinated,
            chart,
            own_company_name=own_company,
        )
        is None
    )
