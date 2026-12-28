"""v0.6.3 code audit sertleştirme ve düşük kapsamlı modül regresyon testleri (sentetik)."""

from __future__ import annotations

import json
import zipfile
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from openpyxl import Workbook

from bank2luca.auto_discover import DiscoveredFiles
from bank2luca.bank_account_selectors import (
    pick_interest_income_642_account,
    pick_payroll_335_account,
    pick_pos_maintenance_account,
    pick_withholding_193_account,
)
from bank2luca.booked_ledger import (
    BookedEntry,
    BookedLedgerIndex,
    load_prior_luca_outputs,
    parse_luca_muavin_xlsx,
)
from bank2luca.chart import ChartOfAccounts
from bank2luca.company_identity import (
    CompanyIdentity,
    detect_active_company,
    extract_owner_from_tabular_header,
    find_foreign_company_statements,
    is_clearly_different_company,
)
from bank2luca.llm_client import OllamaClient
from bank2luca.memory import MemoryStore
from bank2luca.models import AccountInfo, MatchDecision, StatementRow
from bank2luca.pipeline import _classify_row
from bank2luca.rules_engine import (
    RulesEngine,
    load_effective_rules_and_virman_tags,
)
from bank2luca.virman_index import CrossStatementIndex, resolve_group_sum_matches


def _write_xlsx(path: Path, rows: list[list[object]]) -> Path:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for row in rows:
        ws.append(row)
    wb.save(path)
    return path


def test_pipeline_rejects_any_rule_returning_self_bank_account() -> None:
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.0001", name="Örnek Banka TL", currency="TRY"),
            AccountInfo(code="320.01.0001", name="Örnek Tedarikçi Ltd.", currency="TRY"),
        ]
    )
    rules = RulesEngine(load_effective_rules_and_virman_tags()[0])
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 9, 10),
        description="ozel test kurali tetikleyici",
        amount=Decimal("-100.00"),
        direction="out",
        currency="TRY",
    )
    from bank2luca.models import Rule

    custom_engine = RulesEngine(
        [
            Rule(
                rule_id="custom_self_bug",
                name="Hatalı öz-hesap kuralı",
                priority=1,
                account_code="102.01.0001",
                direction="out",
                keywords=("ozel test kurali",),
            ),
            *rules.rules,
        ]
    )
    dec = _classify_row(
        row,
        custom_engine,
        MemoryStore(),
        chart,
        llm_client=None,
        bank_account_code="102.01.0001",
    )
    assert dec.account_code != "102.01.0001"
    assert dec.source == "unmatched"


def test_bank_account_selectors_exclude_and_fallback_behavior() -> None:
    chart_gecici_only = ChartOfAccounts(
        [AccountInfo(code="193.01.0001", name="Peşin Ödenen Geçici Vergi")]
    )
    # Tek hesap exclude edilince docstring gereği leaves havuzuna geri düşer.
    picked_fallback = pick_withholding_193_account(chart_gecici_only)
    assert picked_fallback is not None and picked_fallback.code == "193.01.0001"

    chart_mixed = ChartOfAccounts(
        [
            AccountInfo(code="193.01.0001", name="Peşin Ödenen Geçici Vergi"),
            AccountInfo(code="193.01.0002", name="Mevduat Stopaj Kesintisi"),
            AccountInfo(code="642.01.0001", name="Akbank Faiz Geliri"),
            AccountInfo(code="642.02.0001", name="VakıfBank Faiz Geliri"),
            AccountInfo(code="335.01.0001", name="Personel Maaş Ödemeleri"),
            AccountInfo(code="335.01.0002", name="Personel Avans"),
            AccountInfo(code="780.01.0001", name="ÖKC Hizmet Bedeli"),
            AccountInfo(code="770.01.0001", name="POS Bakım Ücreti"),
            AccountInfo(code="770.01.0002", name="Personel POS Bakım"),
        ]
    )
    # exclude_substrings sonrası 1 hesap kaldığından bank_key olmadan da stopaj seçilir.
    picked_stopaj = pick_withholding_193_account(chart_mixed)
    assert picked_stopaj is not None and picked_stopaj.code == "193.01.0002"

    picked_642 = pick_interest_income_642_account(
        chart_mixed,
        description_text="VakıfBank mevduat faizi",
    )
    assert picked_642 is not None and picked_642.code == "642.02.0001"

    picked_avans, review_avans, _ = pick_payroll_335_account(
        chart_mixed,
        description_text="Personel avans ödemesi",
    )
    assert picked_avans is not None and picked_avans.code == "335.01.0002"
    assert review_avans is False

    mem = MemoryStore()
    mem.learn("pos bakim hizmeti", "770.01.0001", source="rule")
    picked_maint = pick_pos_maintenance_account(chart_mixed, memory=mem)
    assert picked_maint is not None and picked_maint.code == "770.01.0001"


def test_llm_client_truncates_allowed_codes_to_visible_15_and_closes() -> None:
    seen_payloads: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/chat":
            body = json.loads(request.content.decode("utf-8"))
            seen_payloads.append(body)
            return httpx.Response(
                200,
                json={
                    "message": {
                        "content": json.dumps(
                            {
                                "account_code": "120.01.0016",
                                "confidence": 0.9,
                                "reason": "gizli aday",
                            }
                        )
                    },
                    "prompt_eval_count": 10,
                    "eval_count": 5,
                },
            )
        return httpx.Response(404)

    candidates = [
        AccountInfo(code=f"120.01.{i:04d}", name=f"Ornek Firma {i}") for i in range(1, 19)
    ]
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 9, 10),
        description="Gelen transfer",
        amount=Decimal("500.00"),
        direction="in",
        currency="TRY",
    )
    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        llm = OllamaClient(model="llama3.2:latest", client=http_client)
        dec = llm.suggest_account(row, candidates)
    assert dec is None
    assert len(seen_payloads) == 1
    prompt_text = str(seen_payloads[0]["messages"][1]["content"])  # type: ignore[index]
    assert "120.01.0015" in prompt_text
    assert "120.01.0016" not in prompt_text

    # Context manager kendi oluşturduğu istemciyi güvenle kapatmalı.
    with OllamaClient(model="llama3.2:latest") as owned:
        _ = owned._get_client()
        assert owned._owned_client is not None
    assert owned._owned_client is None


def test_group_sum_note_includes_currency_for_fx_rows() -> None:
    cross = CrossStatementIndex()
    cross.add_booked_entries(
        [
            BookedEntry(
                account_code="102.02.001",
                entry_date=date(2026, 9, 16),
                direction="in",
                amount_tl=Decimal("100000.00"),
                source_file="ikinci_usd.csv",
            )
        ]
    )
    rows = [
        (
            StatementRow(
                row_index=i,
                txn_date=date(2026, 9, 15),
                description="PARCALI USD AKTARIM",
                amount=Decimal("-1000.00"),
                direction="out",
                currency="USD",
                exchange_rate=Decimal("50.00"),
            ),
            MatchDecision(
                account_code="999.99.999",
                source="unmatched",
                confidence=0.0,
                reason="unmatched",
                review_required=True,
            ),
        )
        for i in (1, 2)
    ]
    resolved = resolve_group_sum_matches(
        rows,
        "102.01.001",
        cross_statement_index=cross,
    )
    assert all(d.account_code == "102.02.001" for _, d in resolved)
    assert all("2.000,00 USD" in d.reason for _, d in resolved)


def test_rules_engine_single_read_error_message_and_regex_cache(tmp_path: Path) -> None:
    bad_toml = tmp_path / "local_rules.toml"
    bad_toml.write_text("[virman\ntags = ['VRMN']", encoding="utf-8")
    with pytest.raises(ValueError, match="local_rules.toml"):
        load_effective_rules_and_virman_tags(bad_toml)

    good_toml = tmp_path / "good_rules.toml"
    good_toml.write_text(
        """
[virman]
tags = ["VRMN", "vrmn"]

[[rules]]
id = "regex_test"
name = "Regex Örnek"
priority = 5
direction = "out"
regex = "ABONE\\\\s+NO\\\\s*\\\\d+"
account_code = "320.99.0001"

[[rules]]
id = "bad_regex"
name = "Bozuk Regex"
priority = 6
direction = "out"
regex = "[unclosed"
account_code = "320.99.0002"
""",
        encoding="utf-8",
    )
    rules, tags = load_effective_rules_and_virman_tags(good_toml)
    assert tags == ("vrmn",)
    engine = RulesEngine(rules)
    match_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 9, 10),
        description="Abone No 12345 ödemesi",
        amount=Decimal("-250.00"),
        direction="out",
        currency="TRY",
    )
    res = engine.match(match_row)
    assert res is not None and res.account_code == "320.99.0001"


def test_booked_ledger_counter_index_and_muavin_and_prior_luca(tmp_path: Path) -> None:
    idx = BookedLedgerIndex()
    idx.add_counter_entry(
        BookedEntry(
            account_code="331.01.001",
            entry_date=date(2026, 9, 15),
            direction="in",
            amount_tl=Decimal("50000.00"),
        )
    )
    assert (
        idx.find_group_total_counter_account(
            "102.01.001",
            txn_date=date(2026, 9, 14),
            direction="out",
            total_tl=Decimal("50000.00"),
        )
        == "331.01.001"
    )
    assert (
        idx.find_group_total_counter_account(
            "102.01.001",
            txn_date=date(2026, 9, 20),
            direction="out",
            total_tl=Decimal("50000.00"),
        )
        is None
    )
    assert (
        idx.find_group_total_counter_account(
            "102.01.001",
            txn_date=date(2026, 9, 15),
            direction="out",
            total_tl=Decimal("0.00"),
        )
        is None
    )

    muavin_path = _write_xlsx(
        tmp_path / "muavin.xlsx",
        [
            ["Hesap: 102.01.001 ORNEK BANKA TL"],
            ["Tarih", "Fiş No", "Borç", "Alacak"],
            ["15.09.2026", "10", 12500.0, 0.0],
            ["Genel Toplam", "", 12500.0, 0.0],
        ],
    )
    muavin_entries = parse_luca_muavin_xlsx(muavin_path)
    assert len(muavin_entries) == 1
    assert muavin_entries[0].account_code == "102.01.001"
    assert muavin_entries[0].amount_tl == Decimal("12500.00")

    _write_xlsx(
        tmp_path / "ornek_luca_20260915.xlsx",
        [
            ["Fiş No", "Fiş Tarihi", "Hesap Kodu", "Borç Tutarı", "Alacak Tutarı"],
            ["00001", "15.09.2026", "102.01.001", 0.0, 7500.0],
            ["00001", "15.09.2026", "320.01.001", 7500.0, 0.0],
        ],
    )
    prior_entries = load_prior_luca_outputs(tmp_path)
    assert len(prior_entries) == 1
    assert prior_entries[0].account_code == "102.01.001"
    assert prior_entries[0].direction == "out"


def test_company_identity_zip_mizan_majority_and_foreign_detection(tmp_path: Path) -> None:
    yevmiye_xml = """<?xml version="1.0" encoding="UTF-8"?>
<edefter:defter
  xmlns:edefter="http://www.edefter.gov.tr"
  xmlns:gl-cor="http://www.xbrl.org/int/gl/cor/2006-10-25"
  xmlns:gl-bus="http://www.xbrl.org/int/gl/bus/2006-10-25">
  <gl-cor:accountingEntries>
    <gl-bus:entityInformation>
      <gl-bus:entityName>ÖRNEK TEKNOLOJİ SAN. VE TİC. A.Ş.</gl-bus:entityName>
      <gl-bus:uniqueID>1234567890</gl-bus:uniqueID>
    </gl-bus:entityInformation>
    <gl-cor:entryHeader>
      <gl-cor:entryNumber>1</gl-cor:entryNumber>
      <gl-cor:entryDetail>
        <gl-cor:account><gl-cor:accountMainID>102</gl-cor:accountMainID></gl-cor:account>
        <gl-cor:amount>100.00</gl-cor:amount>
        <gl-cor:debitCreditCode>D</gl-cor:debitCreditCode>
      </gl-cor:entryDetail>
    </gl-cor:entryHeader>
  </gl-cor:accountingEntries>
</edefter:defter>
"""
    zip_path = tmp_path / "0000000000-202609-Y-000001.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("0000000000-202609-Y-000001.xml", yevmiye_xml)

    discovered_zip = DiscoveredFiles(root=tmp_path, edefter_zips=[zip_path])
    ident = detect_active_company(discovered_zip)
    assert ident is not None
    assert ident.source == "edefter_zip"
    assert is_clearly_different_company("FARKLI LOJİSTİK İNŞAAT LTD. ŞTİ.", ident) is True

    mizan_path = _write_xlsx(
        tmp_path / "mizan.xlsx",
        [
            ["Mizan Raporu"],
            ["KUZEY GIDA PAZARLAMA LTD. ŞTİ."],
            ["Hesap Kodu", "Hesap Adı"],
        ],
    )
    assert extract_owner_from_tabular_header(mizan_path) == "KUZEY GIDA PAZARLAMA LTD. ŞTİ."
    discovered_mizan = DiscoveredFiles(root=tmp_path, charts=[mizan_path])
    mizan_ident = detect_active_company(discovered_mizan)
    assert mizan_ident is not None and mizan_ident.source == "luca_mizan"

    own_stmt = _write_xlsx(
        tmp_path / "own_stmt.xlsx",
        [["Hesap Sahibi", "ÖRNEK TEKNOLOJİ A.Ş."], ["Tarih", "Açıklama", "Tutar"]],
    )
    foreign_stmt = _write_xlsx(
        tmp_path / "foreign_stmt.xlsx",
        [["Hesap Sahibi", "YABANCI HOLDİNG GIDA A.Ş."], ["Tarih", "Açıklama", "Tutar"]],
    )
    discovered_stmt = DiscoveredFiles(root=tmp_path, statements=[own_stmt, foreign_stmt])
    stmt_ident = detect_active_company(discovered_stmt)
    assert stmt_ident is not None and stmt_ident.source == "statement_majority"

    foreign = find_foreign_company_statements(
        [own_stmt, foreign_stmt],
        CompanyIdentity(name="ÖRNEK TEKNOLOJİ A.Ş.", core_tokens=ident.core_tokens),
    )
    assert len(foreign) == 1
    assert foreign[0][0] == foreign_stmt
