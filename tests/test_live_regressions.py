"""Canlı testte tespit edilen 7 regresyon için %100 sentetik test paketi."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from openpyxl import load_workbook

from bank2luca.booked_ledger import BookedEntry, BookedLedgerIndex
from bank2luca.chart import ChartOfAccounts
from bank2luca.cli import _render_result
from bank2luca.llm_client import OllamaClient
from bank2luca.models import AccountInfo, MatchDecision, StatementRow
from bank2luca.pipeline import (
    _validate_post_llm_decision,
    run_statement_pipeline,
)
from bank2luca.rules_engine import match_generic_accounting_rule, match_self_company_virman
from bank2luca.sanitizer import build_clean_description, strip_toxic_phrases
from bank2luca.workspace import WorkspacePaths, load_profile


def test_a_own_company_name_never_hijacks_payroll_supplier_or_pos() -> None:
    """(a) Kendi şirket adı geçen maaş, tedarikçi ve POS satırları asla virman olmaz."""
    own = "SENTETIK TICARET A.S."
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VakıfBank TRY", currency="TRY"),
            AccountInfo(code="102.02.001", name="İş Bankası TRY", currency="TRY"),
            AccountInfo(code="320.01.001", name="TEDARIKCI LTD. STI.", currency="TRY"),
        ]
    )
    rows = [
        StatementRow(
            row_index=1,
            txn_date=date(2026, 8, 5),
            description="SENTETIK TICARET A.S. Temmuz Personel Maaş Ödemesi Gönd. Bank. Kodu= 15",
            amount=Decimal("-50000.00"),
            direction="out",
        ),
        StatementRow(
            row_index=2,
            txn_date=date(2026, 8, 5),
            description="SENTETIK TICARET A.S. POS Üye İşyeri Debit Kart Blokaj Çözümü",
            amount=Decimal("12000.00"),
            direction="in",
        ),
        StatementRow(
            row_index=3,
            txn_date=date(2026, 8, 5),
            description="SENTETIK TICARET A.S. hesabından TEDARIKCI LTD. STI. ödeme",
            amount=Decimal("-8000.00"),
            direction="out",
            counterparty="TEDARIKCI LTD. STI.",
        ),
    ]
    for row in rows:
        dec = match_self_company_virman(
            row,
            chart,
            own_company_name=own,
            bank_account_code="102.02.001",
        )
        assert dec is None, row.description


def test_b_same_day_reversal_pairs_4_plus_4_skipped_with_zero_llm(tmp_path: Path) -> None:
    """(b) 4+4 `TERS İŞLEM` çiftleri net 0,00 TL olarak atlanır ve LLM'e (649.*) gitmez."""
    llm_hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_hits
        if request.url.path == "/api/chat":
            llm_hits += 1
            return httpx.Response(
                200,
                json={
                    "prompt_eval_count": 10,
                    "eval_count": 5,
                    "message": {
                        "content": json.dumps(
                            {"account_code": "649.01.001", "confidence": 0.9, "reason": "x"}
                        )
                    },
                },
            )
        return httpx.Response(404)

    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VakıfBank TRY", currency="TRY"),
            AccountInfo(code="649.01.001", name="Bilgi İşlem İadeleri", currency="TRY"),
        ]
    )
    chart.save_cache(ws.accounts_cache_path)

    lines = ["Tarih;Açıklama;Tutar"]
    for i in range(1, 5):
        amt = f"{i * 1000},00"
        lines.append(f"10.08.2026;TAK.TİC.KRD. TAHSİLAT KRD-{i};-{amt}")
        lines.append(f"10.08.2026;TERS İŞLEM - TAK.TİC.KRD. TAHSİLAT KRD-{i};{amt}")
    stmt = tmp_path / "ters_islem.csv"
    stmt.write_text("\n".join(lines), encoding="utf-8-sig")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        llm = OllamaClient(model="gemma4:e4b", client=client)
        res = run_statement_pipeline(
            statement_path=stmt,
            profile=load_profile("signed_amount", workspace=ws),
            workspace=ws,
            bank_account_code="102.01.001",
            llm_client=llm,
        )

    assert res.skipped_reversal_count == 8
    assert res.voucher_line_count == 0
    assert llm_hits == 0

    rwb = load_workbook(res.review_report_path)
    rws = rwb["Inceleme_Raporu"]
    sources = {rws.cell(row=r, column=10).value for r in range(2, rws.max_row + 1)}
    assert sources == {"reversal_pair"}
    reasons = [str(rws.cell(row=r, column=13).value) for r in range(2, rws.max_row + 1)]
    assert all("ters işlem çifti" in msg and "net 0,00 TL" in msg for msg in reasons)


def test_c_self_virman_resolved_via_booked_ledger_opposite_102() -> None:
    """(c) Şirket içi virman `booked_ledger` içindeki zıt yönlü `102.*` kaydından bulunur."""
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Banka A TRY", currency="TRY"),
            AccountInfo(code="102.02.001", name="Banka B TRY", currency="TRY"),
        ]
    )
    ledger = BookedLedgerIndex()
    ledger.add_entry(
        BookedEntry(
            account_code="102.02.001",
            entry_date=date(2026, 8, 12),
            direction="in",
            amount_tl=Decimal("75000.00"),
            entry_no="F-900",
        )
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 12),
        description="SENTETIK TICARET A.S. transfer",
        amount=Decimal("-75000.00"),
        direction="out",
        currency="TRY",
    )
    opposite = ledger.find_opposite_102_account("102.01.001", row)
    assert opposite == "102.02.001"

    dec = match_self_company_virman(
        row,
        chart,
        own_company_name="SENTETIK TICARET A.S.",
        bank_account_code="102.01.001",
        opposite_102_code=opposite,
    )
    assert dec is not None
    assert dec.account_code == "102.02.001"
    assert dec.rule_id == "self_company_virman"


def test_d_fx_sale_routes_to_same_bank_try_102_never_600() -> None:
    """(d) USD ekstresinde `DÖVİZ SATIŞI` `600.*` mal satışı değil aynı bankanın TRY 102'sidir."""
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.001",
                name="VakıfBank TRY",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.01.002",
                name="VakıfBank USD",
                currency="USD",
                currency_explicit=True,
            ),
            AccountInfo(code="600.01.001", name="Hurda Demir Satışı", currency="TRY"),
        ]
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 14),
        description="DÖVİZ SATIŞI 1.000,00 USD",
        amount=Decimal("-1000.00"),
        direction="out",
        currency="USD",
    )
    dec = match_generic_accounting_rule(row, chart, bank_account_code="102.01.002")
    assert dec is not None
    assert dec.account_code == "102.01.001"
    assert dec.source == "rule"

    hallucinated = MatchDecision(
        account_code="600.01.001",
        account_name="Hurda Demir Satışı",
        source="llm",
        confidence=0.8,
        reason="Satış kelimesi",
    )
    assert _validate_post_llm_decision(row, hallucinated, chart) is None


def test_e_sanitizer_strips_cari_hesaba_mahsuben_first() -> None:
    """(e) `CARİ HESABA MAHSUBEN` ifadesi temizlemenin ilk adımında kaldırılır."""
    raw = "CARİ HESABA MAHSUBEN ALFA LTD. ŞTİ. fatura ödemesi"
    assert "mahsuben" not in strip_toxic_phrases(raw).lower()
    _, clean = build_clean_description(raw, direction="out")
    assert "mahsuben" not in clean.lower()
    assert "ALFA" in clean
    assert "LTD" not in clean
    assert "ödemesi" not in clean.lower()


def test_f_eft_fee_never_goes_to_180_and_uses_non_personnel_770() -> None:
    """(f) EFT masrafı `180.*` olamaz; açık personel-dışı `770.*`/`780.*` hesabına gider."""
    chart = ChartOfAccounts(
        [
            AccountInfo(code="180.01.001", name="Gelecek Aylara Ait Giderler"),
            AccountInfo(code="770.01.001", name="Brüt Ücretler"),
            AccountInfo(code="770.09.001", name="Genel Giderler"),
        ]
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 16),
        description="EFT Ücret Kesintisi",
        amount=Decimal("-25.00"),
        direction="out",
    )
    dec = match_generic_accounting_rule(row, chart)
    assert dec is not None
    assert dec.account_code == "770.09.001"
    assert dec.review_required is True

    bad_llm = MatchDecision(
        account_code="180.01.001",
        account_name="Gelecek Aylara Ait Giderler",
        source="llm",
        confidence=0.8,
        reason="Gider tahakkuku",
    )
    assert _validate_post_llm_decision(row, bad_llm, chart) is None


def test_g_quality_alarm_triggers_when_fallback_exceeds_3_percent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """(g) `%3` üzeri `999.99.999` oranında `quality_alarm=True` ve kırmızı CLI alarmı üretir."""
    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    chart = ChartOfAccounts([AccountInfo(code="102.01.001", name="Örnek Banka", currency="TRY")])
    chart.save_cache(ws.accounts_cache_path)

    stmt = tmp_path / "alarm.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "10.08.2026;Bilinmeyen Hareket 1;-100,00",
                "11.08.2026;Bilinmeyen Hareket 2;-200,00",
            ]
        ),
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws),
        workspace=ws,
        bank_account_code="102.01.001",
        dry_run=True,
    )
    assert res.quality_alarm is True
    assert res.fallback_rate == 1.0

    _render_result(res)
    out = capsys.readouterr().out
    assert "KALİTE ALARMI" in out
    assert "999.99.999" in out


def test_h_same_day_refund_pair_skipped_as_reversal_pair() -> None:
    """Aynı gün aynı tutarlı `giden işlemin iadesi` + asıl çıkış çifti 0 token atlanır."""
    from bank2luca.pipeline import _partition_reversal_pairs

    out_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 28),
        description="ORNEK ALICI LTD. giden EFT",
        amount=Decimal("-8500.00"),
        direction="out",
        counterparty="ORNEK ALICI LTD.",
    )
    refund_in = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 28),
        description="12345 Sorgu Nolu ORNEK ALICI LTD. tarafına giden işlemin iadesi",
        amount=Decimal("8500.00"),
        direction="in",
        counterparty="ORNEK ALICI LTD.",
    )
    unrelated_out = StatementRow(
        row_index=3,
        txn_date=date(2026, 8, 28),
        description="BASKA FIRMA LTD. giden EFT",
        amount=Decimal("-8500.00"),
        direction="out",
        counterparty="BASKA FIRMA LTD.",
    )
    pending, skipped = _partition_reversal_pairs([unrelated_out, out_row, refund_in], "102.01.001")
    assert [r.row_index for r in pending] == [3]
    assert {r.row_index for r, _ in skipped} == {1, 2}
    assert {d.source for _, d in skipped} == {"reversal_pair"}
