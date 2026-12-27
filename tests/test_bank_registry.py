"""2026 TCMB 70 bankalık merkezi kayıt defteri ve sabit alt kod güvenlik testleri."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from bank2luca.bank_registry import (
    find_bank_keys_in_text,
    list_tcmb_banks,
    lookup_bank_by_code,
    lookup_bank_from_iban,
    strip_intermediary_bank_names,
)
from bank2luca.chart import ChartOfAccounts
from bank2luca.models import UNMATCHED_FALLBACK_CODE, AccountInfo, StatementRow
from bank2luca.rules_engine import RulesEngine


def test_tcmb_registry_contains_70_banks_and_code_lookup() -> None:
    banks = list_tcmb_banks()
    assert len(banks) == 70
    assert len({b.code for b in banks}) == 70
    assert len({b.key for b in banks}) == 70

    vakif = lookup_bank_by_code("15")
    assert vakif is not None
    assert vakif.code == "0015"
    assert vakif.key == "vakifbank"

    adil = lookup_bank_by_code("0215")
    assert adil is not None
    assert adil.code == "0215"
    assert "Adil Katılım" in adil.name

    iktisat = lookup_bank_by_code("0216")
    assert iktisat is not None
    assert iktisat.code == "0216"
    assert "İktisat Katılım" in iktisat.name

    assert lookup_bank_by_code("9999") is None


def test_lookup_bank_from_turkish_iban() -> None:
    cases = {
        "TR00 0001 5000 0000 0000 0000 00": ("0015", "vakifbank"),
        "TR000021000000000000000000": ("0210", "vakifkatilim"),
        "TR00 0020 6000 0000 0000 0000 00": ("0206", "turkiyefinans"),
        "TR000020500000000000000000": ("0205", "kuveyt"),
    }
    for iban, (expected_code, expected_key) in cases.items():
        info = lookup_bank_from_iban(iban)
        assert info is not None, iban
        assert info.code == expected_code
        assert info.key == expected_key


def test_find_banks_distinguishes_participation_banks() -> None:
    assert "vakifkatilim" in find_bank_keys_in_text("Vakıf Katılım Hesabı")
    assert "vakifbank" not in find_bank_keys_in_text("Vakıf Katılım Hesabı")
    assert "ziraatkatilim" in find_bank_keys_in_text("Ziraat Katılım Bankası")
    assert "ziraat" not in find_bank_keys_in_text("Ziraat Katılım Bankası")
    assert "turkiyefinans" in find_bank_keys_in_text("Türkiye Finans Katılım")


def test_strip_intermediary_bank_names_keeps_counterparty() -> None:
    raw = "Türkiye Garanti Bankası A.Ş. ORNEK DEMIR LTD. ŞTİ. T.C. Ziraat Bankası A.Ş."
    cleaned = strip_intermediary_bank_names(raw)
    assert "ORNEK DEMIR LTD." in cleaned
    assert "Garanti" not in cleaned
    assert "Ziraat" not in cleaned


def test_default_rules_never_fall_back_to_770_01_001() -> None:
    engine = RulesEngine.from_workspace()
    chart_only_personnel = ChartOfAccounts(
        [
            AccountInfo(code="770.01.001", name="Brüt Ücretler"),
            AccountInfo(code="770.01.002", name="SGK İşveren Payı"),
        ]
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 15),
        description="EFT BSMV Kesintisi",
        amount=Decimal("-15.00"),
        direction="out",
    )
    decision = engine.match(row, chart=chart_only_personnel)
    assert decision is not None
    assert decision.account_code == UNMATCHED_FALLBACK_CODE
    assert decision.review_required is True
    assert decision.source == "unmatched"


def test_match_bank_account_candidates_extracts_hints_once(tmp_path, monkeypatch) -> None:
    import bank2luca.chart as chart_mod

    stmt = tmp_path / "demo_bank_999888.csv"
    stmt.write_text("Tarih;Açıklama;Tutar\n01.08.2026;Test;-10,00\n", encoding="utf-8-sig")
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Demo Banka TRY 999888", currency="TRY"),
            AccountInfo(code="102.02.001", name="Baska Banka TRY 111222", currency="TRY"),
        ]
    )
    orig = chart_mod.extract_statement_bank_hints
    count = 0

    def spy(path):
        nonlocal count
        count += 1
        return orig(path)

    monkeypatch.setattr(chart_mod, "extract_statement_bank_hints", spy)
    hit, _ = chart_mod.match_bank_account_candidates(
        stmt,
        chart,
        learned_bank_map={"iban:TR000000000000000000000000": "102.02.001"},
    )
    assert hit is not None and hit.code == "102.01.001"
    assert count == 1
