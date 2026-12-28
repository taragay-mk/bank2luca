"""v0.6.10 muhasebe alanı sertleştirme regresyon testleri."""

from __future__ import annotations

import logging
import urllib.error
from datetime import date, timedelta
from decimal import Decimal
from email.message import Message
from pathlib import Path

import pytest

from bank2luca.models import MatchDecision, ProfileConfig, StatementRow
from bank2luca.pipeline import _filter_duplicate_virmans, run_statement_pipeline
from bank2luca.statement_parser import check_running_balance_continuity
from bank2luca.tabular import read_csv_rows
from bank2luca.tcmb import DEFAULT_MAX_REWIND_DAYS, TcmbRateClient
from bank2luca.virman_index import CrossStatementIndex, IntraCompanyTransferRegistry
from bank2luca.workspace import WorkspacePaths

SAMPLE_TCMB_XML = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Tarih_Date Date="01.12.2026">'
    b'  <Currency CurrencyCode="EUR"><Unit>1</Unit><ForexBuying>36.5000</ForexBuying></Currency>'
    b"</Tarih_Date>"
)


def _row(
    idx: int,
    amt: str,
    bal: str | None,
    *,
    day: int = 1,
    currency: str = "TRY",
    direction: str = "in",
    rate: str | None = None,
) -> StatementRow:
    dec = Decimal(amt)
    signed = dec if direction == "in" else -abs(dec)
    return StatementRow(
        row_index=idx,
        txn_date=date(2026, 12, day),
        description=f"Hareket {idx}",
        amount=signed,
        direction=direction,  # type: ignore[arg-type]
        currency=currency,
        balance=Decimal(bal) if bal is not None else None,
        exchange_rate=Decimal(rate) if rate is not None else None,
    )


def test_running_balance_continuity_forward_reverse_missing_and_noop() -> None:
    fwd = [
        _row(1, "100.00", "1000.00", direction="in"),
        _row(2, "250.00", "1250.00", direction="in"),
        _row(3, "50.00", "1200.00", direction="out"),
    ]
    assert check_running_balance_continuity(fwd) == []

    rev = list(reversed(fwd))
    assert check_running_balance_continuity(rev) == []

    missing_mid = [
        _row(1, "100.00", "1000.00", direction="in"),
        _row(3, "50.00", "1200.00", direction="out"),
    ]
    warns = check_running_balance_continuity(missing_mid)
    assert any("Bakiye süreklilik uyarısı" in w and "satır 3" in w for w in warns)
    assert any("Net bakiye tutarsızlığı" in w for w in warns)

    no_bal = [_row(1, "100.00", None), _row(2, "50.00", None, direction="out")]
    assert check_running_balance_continuity(no_bal) == []


def test_pipeline_propagates_csv_balance_continuity_warning(tmp_path: Path) -> None:
    csv_path = tmp_path / "broken_bal.csv"
    csv_path.write_text(
        "Tarih;Açıklama;Tutar;Bakiye\n"
        "01.12.2026;İlk giriş;100,00;1000,00\n"
        "02.12.2026;Kopuk satır;-50,00;1200,00\n",
        encoding="utf-8",
    )
    profile = ProfileConfig(
        name="signed_test",
        mode="signed_amount",
        columns={
            "date": ("tarih",),
            "description": ("aciklama",),
            "amount": ("tutar",),
            "balance": ("bakiye",),
        },
    )
    ws = WorkspacePaths.from_root(tmp_path)
    result = run_statement_pipeline(
        statement_path=csv_path,
        profile=profile,
        workspace=ws,
        bank_account_code="102.01.001",
        dry_run=True,
    )
    assert any("Bakiye süreklilik uyarısı" in w for w in result.warnings)


def test_tcmb_12_day_holiday_rewind_empty_xml_and_exhausted_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert DEFAULT_MAX_REWIND_DAYS == 15
    txn_date = date(2026, 12, 16)
    target_bulletin = txn_date - timedelta(days=12)  # 2026-12-04 (Friday)
    target_token = target_bulletin.strftime("%d%m%Y")

    def holiday_fetcher(url: str, _timeout: float) -> bytes:
        if target_token in url:
            return SAMPLE_TCMB_XML
        raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)

    client = TcmbRateClient(fetcher=holiday_fetcher, dry_run=True)
    res = client.get_rate(txn_date, "EUR")
    assert res is not None
    assert res.bulletin_date == target_bulletin
    assert res.rate == Decimal("36.50000000")

    # Empty valid XML must be rejected and NOT cached
    empty_client = TcmbRateClient(
        fetcher=lambda _u, _t: b"<Tarih_Date/>",
        dry_run=True,
        failure_threshold=2,
    )
    assert empty_client.get_rate(date(2026, 12, 2), "EUR") is None
    assert empty_client._bulletins == {}
    assert empty_client._date_map == {}

    # Exhausted 404 rewind logs warning with start_date and max_rewind_days
    def always_404(url: str, _timeout: float) -> bytes:
        raise urllib.error.HTTPError(url, 404, "Not Found", Message(), None)

    miss_client = TcmbRateClient(fetcher=always_404, max_rewind_days=3, dry_run=True)
    with caplog.at_level(logging.WARNING, logger="bank2luca.tcmb"):
        assert miss_client.get_rate(date(2026, 12, 10), "EUR") is None
    assert any("2026-12-09" in r.message and "3 gün" in r.message for r in caplog.records)


def test_cross_currency_virman_symmetric_matching_and_spread_review_flag() -> None:
    try_out = _row(1, "36500.00", None, currency="TRY", direction="out")
    eur_in_exact = _row(2, "1000.00", None, currency="EUR", direction="in", rate="36.50")

    idx = CrossStatementIndex()
    idx.add_statement_rows("102.01.001", [try_out], source_file="try.xlsx")
    idx.add_statement_rows("102.02.001", [eur_in_exact], source_file="eur.xlsx")

    eur_hit = idx.find_counter_leg("102.01.001", try_out)
    try_hit = idx.find_counter_leg("102.02.001", eur_in_exact)
    assert eur_hit is not None and eur_hit.bank_code == "102.02.001"
    assert try_hit is not None and try_hit.bank_code == "102.01.001"

    # Exact (<= 0.05 TL) opposite leg is still silently suppressed
    reg_exact = IntraCompanyTransferRegistry()
    dec_to_eur = MatchDecision(
        account_code="102.02.001", source="rule", confidence=0.95, reason="v"
    )
    dec_to_try = MatchDecision(
        account_code="102.01.001", source="rule", confidence=0.95, reason="v"
    )
    _v1, _r1, skip1 = _filter_duplicate_virmans(
        [(try_out, dec_to_eur)], "102.01.001", "try.xlsx", reg_exact
    )
    v2, r2, skip2 = _filter_duplicate_virmans(
        [(eur_in_exact, dec_to_try)], "102.02.001", "eur.xlsx", reg_exact
    )
    assert skip1 == 0 and skip2 == 1
    assert v2 == [] and "Mükerrer" in r2[0][1].reason

    # Spot vs TCMB spread (36500 vs 36420 -> 80 TL, within 3%) is NOT suppressed; flagged 646/656
    eur_in_tcmb = _row(3, "1000.00", None, currency="EUR", direction="in", rate="36.42")
    reg_spread = IntraCompanyTransferRegistry()
    _filter_duplicate_virmans([(try_out, dec_to_eur)], "102.01.001", "try.xlsx", reg_spread)
    v_sp, r_sp, skip_sp = _filter_duplicate_virmans(
        [(eur_in_tcmb, dec_to_try)],
        "102.02.001",
        "eur.xlsx",
        reg_spread,
    )
    assert skip_sp == 0
    assert len(v_sp) == 1
    assert r_sp[0][1].review_required is True
    assert r_sp[0][1].account_code == "102.01.001"
    assert "Döviz virman kur farkı (muhtemel 646/656 kontrolü): 80.00 TL" in r_sp[0][1].reason


def test_csv_multiline_crlf_normalized_cross_platform(tmp_path: Path) -> None:
    csv_path = tmp_path / "crlf_multi.csv"
    payload = 'Tarih;Açıklama;Tutar\r\n01.12.2026;"İlk satır\r\nİkinci satır";100,00\r\n'
    csv_path.write_bytes(payload.encode("utf-8"))
    rows = read_csv_rows(csv_path, delimiter=";")
    assert len(rows) == 2
    assert rows[1][1] == "İlk satır\nİkinci satır"
