"""Dövizli muhasebe kuralları (L/M/N sütunları, FX cari yönlendirme, döviz alım/satım) testleri."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from bank2luca.chart import ChartOfAccounts
from bank2luca.luca_writer import build_voucher_lines, validate_voucher_balance, write_luca_workbook
from bank2luca.memory import MemoryStore
from bank2luca.models import AccountInfo, MatchDecision, StatementRow
from bank2luca.pipeline import run_statement_pipeline
from bank2luca.workspace import WorkspacePaths, load_profile


def test_normal_fx_with_rate_writes_lmn_on_both_legs(tmp_path: Path) -> None:
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 10),
        description="ABC LTD. Fatura Ödemesi",
        amount=Decimal("-100.00"),
        direction="out",
        currency="USD",
        exchange_rate=Decimal("35.25"),
    )
    decision = MatchDecision(
        account_code="320.01.002", source="rule", confidence=0.9, reason="test"
    )
    lines = build_voucher_lines([(row, decision)], bank_account_code="102.01.002")
    validate_voucher_balance(lines)

    bank_line, counter_line = lines
    for line in (bank_line, counter_line):
        assert line.currency == "USD"
        assert line.exchange_rate == Decimal("35.25")
        assert line.fx_amount == Decimal("100.00")
    assert bank_line.credit == Decimal("3525.00")
    assert counter_line.debit == Decimal("3525.00")

    out_path = tmp_path / "fx_both_legs.xlsx"
    write_luca_workbook(lines, out_path)
    wb = load_workbook(out_path)
    ws = wb[wb.sheetnames[0]]
    assert ws.cell(row=2, column=12).value == "USD"
    assert ws.cell(row=3, column=12).value == "USD"
    assert ws.cell(row=2, column=14).value == 100.0
    assert ws.cell(row=3, column=14).value == 100.0


def test_normal_fx_without_rate_keeps_lmn_on_both_legs_and_flags_review(tmp_path: Path) -> None:
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 11),
        description="XYZ LTD. USD Tahsilat",
        amount=Decimal("250.00"),
        direction="in",
        currency="USD",
        exchange_rate=None,
    )
    decision = MatchDecision(account_code="120.01.002", source="memory", confidence=0.9, reason="m")
    lines = build_voucher_lines([(row, decision)], bank_account_code="102.01.002")
    validate_voucher_balance(lines)

    for line in lines:
        assert line.currency == "USD"
        assert line.exchange_rate is None
        assert line.fx_amount == Decimal("250.00")
        assert line.debit == Decimal("0.00")
        assert line.credit == Decimal("0.00")


def test_fx_cari_sibling_routing_and_missing_sibling_warning(tmp_path: Path) -> None:
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.002", name="AKBANK USD", currency="USD", currency_explicit=True
            ),
            AccountInfo(
                code="120.01.001", name="ABC LTD.", currency="TRY", currency_explicit=False
            ),
            AccountInfo(
                code="120.01.002",
                name="ABC LTD. USD",
                currency="USD",
                currency_explicit=True,
            ),
            AccountInfo(code="120.02.001", name="TEK CARI LTD.", currency="TRY"),
        ]
    )
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart.save_cache(ws_paths.accounts_cache_path)

    memory = MemoryStore(ws_paths.memory_path)
    # CACHE içinde TL cari kayıtlı olsa bile USD harekette kardeş USD cariye yönlendirmeli
    memory.learn("ABC LTD. Tahsilat", "120.01.001", direction="in", source="manual")
    memory.learn("TEK CARI LTD. Tahsilat", "120.02.001", direction="in", source="manual")
    memory.save()

    stmt = tmp_path / "usd_ekstre.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar;Para Birimi",
                "12.12.2026;ABC LTD. Tahsilat Kur: 35,00;100,00;USD",
                "13.12.2026;TEK CARI LTD. Tahsilat;50,00;USD",
            ]
        ),
        encoding="utf-8-sig",
    )

    result = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.002",
    )
    assert result.row_count == 2

    luca_wb = load_workbook(result.luca_output_path)
    luca_ws = luca_wb[luca_wb.sheetnames[0]]
    # İlk hareketin karşı bacağı 120.01.001 yerine 120.01.002 olmalı
    assert luca_ws.cell(row=3, column=4).value == "120.01.002"
    assert luca_ws.cell(row=3, column=12).value == "USD"
    # İkinci hareket için kardeş USD cari yok -> inceleme uyarısı
    rev_wb = load_workbook(result.review_report_path)
    rev_ws = rev_wb["Inceleme_Raporu"]
    assert rev_ws.cell(row=3, column=12).value == "EVET"
    assert "Dövizli cari alt hesap bulunamadı" in str(rev_ws.cell(row=3, column=13).value)


def test_fx_exchange_writes_empty_lmn_on_tl_leg_and_8dp_rate(tmp_path: Path) -> None:
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 14),
        description="Döviz Satış İşlemi",
        amount=Decimal("-300.00"),
        direction="out",
        currency="USD",
        tl_amount=Decimal("10000.00"),
        exchange_rate=None,
        is_fx_exchange=True,
    )
    decision = MatchDecision(
        account_code="102.01.001", source="rule", confidence=0.9, reason="swap"
    )
    lines = build_voucher_lines([(row, decision)], bank_account_code="102.01.002")
    validate_voucher_balance(lines)

    fx_leg, tl_leg = lines
    expected_rate = Decimal("33.33333333")
    assert fx_leg.account_code == "102.01.002"
    assert fx_leg.credit == Decimal("10000.00")
    assert fx_leg.currency == "USD"
    assert fx_leg.exchange_rate == expected_rate
    assert fx_leg.fx_amount == Decimal("300.00")

    assert tl_leg.account_code == "102.01.001"
    assert tl_leg.debit == Decimal("10000.00")
    assert tl_leg.currency is None
    assert tl_leg.exchange_rate is None
    assert tl_leg.fx_amount is None

    out_path = tmp_path / "fx_swap.xlsx"
    write_luca_workbook(lines, out_path)
    wb = load_workbook(out_path)
    ws = wb[wb.sheetnames[0]]
    assert ws.cell(row=2, column=12).value == "USD"
    assert ws.cell(row=3, column=12).value is None
    assert ws.cell(row=3, column=13).value is None
    assert ws.cell(row=3, column=14).value is None

    # Pipeline üzerinden döviz alım/satım çift kayıt uyarı notunu da doğrula
    ws_paths = WorkspacePaths.from_root(tmp_path / "swap_ws")
    stmt = tmp_path / "swap_ws" / "fx_swap.csv"
    stmt.parent.mkdir(parents=True, exist_ok=True)
    stmt.write_text(
        "Tarih;Açıklama;Tutar;Para Birimi\n14.12.2026;Döviz Satış Kur: 35,00;-100,00;USD\n",
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.002",
    )
    rev_wb = load_workbook(res.review_report_path)
    rev_ws = rev_wb["Inceleme_Raporu"]
    assert rev_ws.cell(row=2, column=12).value == "EVET"
    assert "Döviz alım/satım — karşı ekstre ile çift kayıt kontrolü" in str(
        rev_ws.cell(row=2, column=13).value
    )


def test_mizan_usd_updates_currency_before_tcmb_lookup(tmp_path: Path) -> None:
    from bank2luca.tcmb import TcmbRateClient

    sample_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<Tarih_Date Tarih="11.12.2026" Date="12/11/2026">
  <Currency CurrencyCode="USD">
    <Unit>1</Unit>
    <ForexBuying>40.0000</ForexBuying>
  </Currency>
</Tarih_Date>
"""
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.06.1002", name="VAKIFBANK USD", currency="USD", currency_explicit=True
            ),
            AccountInfo(
                code="770.01.001", name="Banka Komisyon", currency="USD", currency_explicit=True
            ),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    # Ekstrede para birimi sütunu yok (varsayılan TRY olarak okunur)
    stmt = tmp_path / "vakif_usd_no_col.csv"
    stmt.write_text("Tarih;Açıklama;Tutar\n14.12.2026;EFT BSMV;-25,00\n", encoding="utf-8-sig")

    tcmb_client = TcmbRateClient(
        cache_path=ws_paths.tcmb_cache_path,
        fetcher=lambda _u, _t: sample_xml,
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.06.1002",
        tcmb_client=tcmb_client,
    )
    assert res.statement_currency == "USD"
    assert res.total_out == Decimal("25.00")
    assert res.total_out_tl == Decimal("1000.00")


def test_chart_layer_matches_unseen_cari_account(tmp_path: Path) -> None:
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VAKIFBANK TL", currency="TRY"),
            AccountInfo(code="120.01.005", name="YILDIZ TEKNOLOJİ A.Ş.", currency="TRY"),
            AccountInfo(code="320.01.009", name="ANKARA LOJİSTİK LTD. ŞTİ.", currency="TRY"),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "cari_ekstre.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "12.12.2026;YILDIZ TEKNOLOJI A.S. Havale Tahsilatı;5.000,00",
                "13.12.2026;ANKARA LOJISTIK LTD Fatura Ödemesi;-1.200,00",
            ]
        ),
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.001",
    )
    assert res.layer_counts["CHART"] == 2
    assert res.matched_count == 2


def test_signed_amount_usd_inflow_and_outflow_both_have_tl_amounts(tmp_path: Path) -> None:
    from bank2luca.tcmb import TcmbRateClient

    sample_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<Tarih_Date Tarih="11.12.2026" Date="12/11/2026">
  <Currency CurrencyCode="USD">
    <Unit>1</Unit>
    <ForexBuying>49.5000</ForexBuying>
  </Currency>
</Tarih_Date>
"""
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.1002", name="ISBANK USD", currency="USD", currency_explicit=True
            ),
            AccountInfo(
                code="120.01.001", name="ORNEK ALICI USD", currency="USD", currency_explicit=True
            ),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "isbank_usd.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "14.12.2026;ORNEK ALICI USD Tahsilat;100,00",
                "14.12.2026;Döviz Satış;-100,00",
            ]
        ),
        encoding="utf-8-sig",
    )
    tcmb_client = TcmbRateClient(
        cache_path=ws_paths.tcmb_cache_path,
        fetcher=lambda _u, _t: sample_xml,
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.1002",
        tcmb_client=tcmb_client,
    )
    assert res.statement_currency == "USD"
    assert res.total_in_tl == Decimal("4950.00")
    assert res.total_out_tl == Decimal("4950.00")
    assert res.voucher_balance_ok is True

    wb = load_workbook(res.luca_output_path)
    ws = wb[wb.sheetnames[0]]
    # Çıkış USD satırının 102 Alacak TL (I), L (USD), M (kur), N (100.0) dolu olmalı
    assert ws.cell(row=4, column=9).value == 4950.0
    assert ws.cell(row=4, column=12).value == "USD"
    assert ws.cell(row=4, column=13).value == 49.5
    assert ws.cell(row=4, column=14).value == 100.0
