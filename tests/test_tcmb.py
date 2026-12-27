"""TCMB XML kur istemcisi için %100 çevrimdışı (mock fetcher) sentetik testler."""

from __future__ import annotations

import io
import urllib.error
from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

import bank2luca.cli as cli_mod
from bank2luca.chart import ChartOfAccounts
from bank2luca.models import AccountInfo
from bank2luca.pipeline import run_statement_pipeline
from bank2luca.tcmb import (
    BREAKER_WARNING,
    TcmbRateClient,
    build_tcmb_url,
    parse_tcmb_xml,
)
from bank2luca.workspace import WorkspacePaths, load_profile

SAMPLE_TCMB_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<Tarih_Date Tarih="11.12.2026" Date="12/11/2026">
  <Currency CrossOrder="0" Kod="USD" CurrencyCode="USD">
    <Unit>1</Unit>
    <ForexBuying>35.2500</ForexBuying>
    <ForexSelling>35.3100</ForexSelling>
  </Currency>
  <Currency CrossOrder="9" Kod="EUR" CurrencyCode="EUR">
    <Unit>1</Unit>
    <ForexBuying>38.1250</ForexBuying>
    <ForexSelling>38.1900</ForexSelling>
  </Currency>
  <Currency CrossOrder="11" Kod="JPY" CurrencyCode="JPY">
    <Unit>100</Unit>
    <ForexBuying>23.4567</ForexBuying>
    <ForexSelling>23.6000</ForexSelling>
  </Currency>
</Tarih_Date>
"""


def _http_404(url: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, 404, "Not Found", hdrs=None, fp=io.BytesIO(b""))


def test_parse_tcmb_xml_handles_unit_and_8dp_rounding() -> None:
    rates = parse_tcmb_xml(SAMPLE_TCMB_XML)
    assert rates["USD"] == Decimal("35.25000000")
    assert rates["EUR"] == Decimal("38.12500000")
    assert rates["JPY"] == Decimal("0.23456700")


def test_tcmb_rewind_weekend_holiday_and_10_day_limit() -> None:
    friday = date(2026, 12, 11)
    friday_url = build_tcmb_url(friday)
    called_urls: list[str] = []

    def fake_fetch(url: str, _timeout: float) -> bytes:
        called_urls.append(url)
        if url == friday_url:
            return SAMPLE_TCMB_XML
        raise _http_404(url)

    client = TcmbRateClient(date_mode="prev-business-day", fetcher=fake_fetch)
    # 14.12.2026 Pazartesi -> prev-business-day 13.12 Pazar, 12.12 Cmt atlanıp 11.12 Cuma çekilir
    res = client.get_rate(date(2026, 12, 14), "USD")
    assert res is not None
    assert res.bulletin_date == friday
    assert res.rate == Decimal("35.25000000")
    assert called_urls == [friday_url]

    # 10 gün boyunca 404 dönünce None vermeli, çökmemeli
    def always_404(url: str, _timeout: float) -> bytes:
        raise _http_404(url)

    empty_client = TcmbRateClient(max_rewind_days=10, fetcher=always_404)
    assert empty_client.get_rate(date(2026, 12, 14), "USD") is None


def test_tcmb_memory_disk_cache_and_dry_run_skips_write(tmp_path: Path) -> None:
    cache_path = tmp_path / "tcmb_rates_cache.json"
    calls = 0

    def fake_fetch(_url: str, _timeout: float) -> bytes:
        nonlocal calls
        calls += 1
        return SAMPLE_TCMB_XML

    # dry_run=True -> önbellek dosyası oluşmamalı
    dry_client = TcmbRateClient(cache_path=cache_path, dry_run=True, fetcher=fake_fetch)
    assert dry_client.get_rate(date(2026, 12, 14), "USD") is not None
    assert not cache_path.exists()
    assert calls == 1

    # Normal mod -> tek ağ çağrısı tüm kurları belleğe ve diske yazar
    client = TcmbRateClient(cache_path=cache_path, dry_run=False, fetcher=fake_fetch)
    assert client.get_rate(date(2026, 12, 14), "USD") is not None
    assert client.get_rate(date(2026, 12, 14), "EUR") is not None
    assert cache_path.is_file()
    assert calls == 2  # dry_client + client (client ikinci EUR için ağa çıkmadı)

    # Yeni istemci disk önbelleğinden okur, ağa hiç çıkmaz
    def fail_if_called(_url: str, _timeout: float) -> bytes:
        raise AssertionError("Ağ çağrısı yapılmamalıydı")

    reloaded = TcmbRateClient(cache_path=cache_path, fetcher=fail_if_called)
    eur = reloaded.get_rate(date(2026, 12, 14), "EUR")
    assert eur is not None
    assert eur.rate == Decimal("38.12500000")


def test_pipeline_tcmb_fills_missing_rate_without_overwriting_existing(tmp_path: Path) -> None:
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.002", name="AKBANK USD", currency="USD", currency_explicit=True
            ),
            AccountInfo(
                code="770.01.001", name="Banka Masrafları", currency="USD", currency_explicit=True
            ),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "usd_tcmb.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar;Para Birimi",
                "14.12.2026;EFT BSMV Komisyon;-10,00;USD",
                "14.12.2026;EFT BSMV Komisyon Kur: 36,00;-10,00;USD",
                "14.12.2026;Döviz Satış İşlemi;-50,00;USD",
            ]
        ),
        encoding="utf-8-sig",
    )

    tcmb_client = TcmbRateClient(
        cache_path=ws_paths.tcmb_cache_path,
        date_mode="prev-business-day",
        fetcher=lambda _url, _timeout: SAMPLE_TCMB_XML,
    )
    result = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.002",
        tcmb_client=tcmb_client,
    )

    luca_wb = load_workbook(result.luca_output_path)
    luca_ws = luca_wb[luca_wb.sheetnames[0]]
    # 1. hareket (kursuz normal USD): TCMB 35.25 -> 352.50 TL her iki bacakta
    assert luca_ws.cell(row=2, column=9).value == 352.5
    assert luca_ws.cell(row=3, column=8).value == 352.5
    assert luca_ws.cell(row=2, column=12).value == "USD"
    assert luca_ws.cell(row=3, column=12).value == "USD"
    assert luca_ws.cell(row=2, column=14).value == 10.0
    assert luca_ws.cell(row=3, column=14).value == 10.0
    # 2. hareket (kendi kuru 36.00 var): TCMB ezmemeli -> 360.00 TL
    assert luca_ws.cell(row=4, column=9).value == 360.0
    # 3. hareket (kendi kuru/TL tutarı olmayan döviz satış): geçici TCMB kuru + inceleme uyarısı
    assert luca_ws.cell(row=6, column=9).value == 1762.5

    rev_wb = load_workbook(result.review_report_path)
    rev_ws = rev_wb["Inceleme_Raporu"]
    assert rev_ws.cell(row=2, column=12).value == "HAYIR"
    assert "TCMB Döviz Alış (11.12.2026): 35.25000000" in str(rev_ws.cell(row=2, column=13).value)
    assert rev_ws.cell(row=4, column=12).value == "EVET"
    assert "Döviz alım/satım" in str(rev_ws.cell(row=4, column=13).value)


def test_tcmb_circuit_breaker_and_cli_flags(tmp_path: Path) -> None:
    parser = cli_mod.build_parser()
    top_args = parser.parse_args(["--no-tcmb", "--tcmb-date-mode", "same-day"])
    assert top_args.no_tcmb is True
    assert top_args.tcmb_date_mode == "same-day"
    run_args = parser.parse_args(["run", "a.csv", "--no-tcmb", "--tcmb-date-mode", "same-day"])
    assert run_args.no_tcmb is True
    assert run_args.tcmb_date_mode == "same-day"

    call_count = 0

    def fail_net(_url: str, _timeout: float) -> bytes:
        nonlocal call_count
        call_count += 1
        raise urllib.error.URLError("offline")

    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    stmt = tmp_path / "offline_usd.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar;Para Birimi",
                "14.12.2026;EFT BSMV;-10,00;USD",
                "15.12.2026;EFT BSMV;-12,00;USD",
                "16.12.2026;EFT BSMV;-15,00;USD",
            ]
        ),
        encoding="utf-8-sig",
    )
    client = TcmbRateClient(failure_threshold=2, fetcher=fail_net)
    result = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.002",
        tcmb_client=client,
    )
    assert client.circuit_open is True
    assert client.warning == BREAKER_WARNING
    assert call_count == 2
    assert result.review_count == 3
    assert BREAKER_WARNING in result.warnings
