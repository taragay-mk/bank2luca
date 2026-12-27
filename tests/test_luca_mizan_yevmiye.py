"""Luca Mizan/Yevmiye XLSX, reset_dimensions, akıllı 102 eşleştirme ve iptal testleri."""

from __future__ import annotations

import warnings
from datetime import date
from pathlib import Path

import pytest
from openpyxl import Workbook

import bank2luca.cli as cli_mod
import bank2luca.tabular as tabular_mod
from bank2luca.auto_discover import discover_directory
from bank2luca.chart import ChartOfAccounts, match_bank_account_candidates
from bank2luca.journal_learner import learn_from_journal_file, parse_luca_yevmiye_xlsx
from bank2luca.memory import MemoryStore
from bank2luca.models import AccountInfo


def _save_xlsx(path: Path, rows: list[list[object]]) -> Path:
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    for row in rows:
        ws.append(row)
    wb.save(path)
    return path


def test_read_xlsx_rows_calls_reset_dimensions_and_suppresses_style_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xlsx_path = _save_xlsx(tmp_path / "mizan.xlsx", [["HESAP KODU", "HESAP ADI"], ["102", "Banka"]])
    reset_called = False
    real_load = tabular_mod.load_workbook

    class SpyWorksheet:
        def __init__(self, inner):
            self._inner = inner

        def reset_dimensions(self) -> None:
            nonlocal reset_called
            reset_called = True
            self._inner.reset_dimensions()

        def iter_rows(self, **kwargs):
            return self._inner.iter_rows(**kwargs)

    class SpyWorkbook:
        def __init__(self, inner):
            self._inner = inner
            self.sheetnames = inner.sheetnames

        @property
        def active(self):
            return SpyWorksheet(self._inner.active)

        def close(self) -> None:
            self._inner.close()

    def spy_load(*args, **kwargs):
        warnings.warn(
            "Workbook contains no default style, apply openpyxl's default",
            UserWarning,
            stacklevel=2,
        )
        return SpyWorkbook(real_load(*args, **kwargs))

    monkeypatch.setattr(tabular_mod, "load_workbook", spy_load)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        rows = tabular_mod.read_xlsx_rows(xlsx_path)

    assert reset_called is True
    assert len(rows) == 2
    assert not [w for w in caught if "Workbook contains no default style" in str(w.message)]


def test_luca_mizan_and_yevmiye_discovery_and_leaf_parsing(tmp_path: Path) -> None:
    mizan_path = _save_xlsx(
        tmp_path / "genel_rapor_01.xlsx",
        [
            ["MİZAN"],
            ["Örnek Firma A.Ş."],
            ["01/10/2026 - 31/10/2026"],
            [],
            ["HESAP KODU", "HESAP ADI", "BORÇ", "ALACAK", "BORÇ BAKİYE", "ALACAK BAKİYE"],
            ["102", "BANKALAR", 10000, 2000, 8000, 0],
            ["102.06", "VAKIFBANK", 10000, 2000, 8000, 0],
            ["102.06.0003", "VAKIFBANK TL 0015000000", 6000, 1000, 5000, 0],
            ["102.06.0004", "VAKIFBANK EUR HESABI", 4000, 1000, 3000, 0],
            ["320.01.0001", "Örnek Tedarikçi A.Ş.", 0, 5000, 0, 5000],
        ],
    )

    yevmiye_path = _save_xlsx(
        tmp_path / "genel_rapor_02.xlsx",
        [
            ["YEVMİYE DEFTERİ"],
            ["Örnek Firma A.Ş."],
            ["01/10/2026 - 31/10/2026"],
            [],
            ["HESAP KODU", "HESAP ADI", "AÇIKLAMA", "BORÇ", "ALACAK"],
            ["01854-----01854-----MAHSUP-----01/10/2026", None, None, None, None],
            ["102", "BANKALAR", "Grup Satırı", 0, 1500],
            ["102.06", "VAKIFBANK", "Ara Satır", 0, 1500],
            ["102.06.0003", "VAKIFBANK TL", "Sentetik Kira Ödemesi", 0, 1500],
            ["320.01.0001", "Örnek Kiracı", "Sentetik Kira Ödemesi", 1500, 0],
        ],
    )

    discovered = discover_directory(tmp_path, max_depth=3)
    assert mizan_path.resolve() in discovered.charts
    assert yevmiye_path.resolve() in discovered.journals_xlsx

    chart = ChartOfAccounts.from_file(mizan_path)
    leaf_102 = chart.leaf_accounts("102")
    assert [acc.code for acc in leaf_102] == ["102.06.0003", "102.06.0004"]
    assert leaf_102[1].currency == "EUR"

    entries = parse_luca_yevmiye_xlsx(yevmiye_path)
    assert {e.account_code for e in entries} == {"102.06.0003", "320.01.0001"}
    assert all(e.entry_no == "01854" for e in entries)
    assert all(e.entry_date == date(2026, 10, 1) for e in entries)

    memory = MemoryStore()
    info = learn_from_journal_file(yevmiye_path, memory)
    assert info["learned"] == 1
    dec = memory.lookup("Sentetik Kira Ödemesi", direction="out")
    assert dec is not None
    assert dec.account_code == "320.01.0001"


def test_smart_102_matching_auto_and_numbered_menu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102", name="BANKALAR"),
            AccountInfo(code="102.01", name="VAKIFBANK"),
            AccountInfo(code="102.01.001", name="VAKIFBANK TL 12345678", currency="TRY"),
            AccountInfo(code="102.01.002", name="GARANTI TL 99887766", currency="TRY"),
            AccountInfo(code="102.01.003", name="GARANTI EUR 55443322", currency="EUR"),
        ]
    )

    # 1) Tek net aday -> sormadan otomatik seçmeli
    unique_stmt = tmp_path / "vakifbank_12345678.csv"
    unique_stmt.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")
    auto_match, _ = match_bank_account_candidates(unique_stmt, chart)
    assert auto_match is not None
    assert auto_match.code == "102.01.001"
    selected_auto = cli_mod._prompt_bank_account_code("", statement_path=unique_stmt, chart=chart)
    assert selected_auto == "102.01.001"

    # 2) Belirsiz adaylar -> hangi ekstre olduğunu yazan numaralı seçim menüsü
    ambig_stmt = tmp_path / "belirsiz_ekstre.csv"
    ambig_stmt.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")
    auto_none, candidates = match_bank_account_candidates(ambig_stmt, chart)
    assert auto_none is None
    assert len(candidates) == 3

    monkeypatch.setattr(cli_mod.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli_mod.console, "input", lambda _prompt: "2")
    chosen = cli_mod._prompt_bank_account_code("", statement_path=ambig_stmt, chart=chart)
    out = capsys.readouterr().out
    assert chosen == candidates[1].code
    assert "belirsiz_ekstre.csv" in out
    assert "[1]" in out and "[2]" in out


def test_cli_keyboard_interrupt_returns_130(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def raise_interrupt(_args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_mod, "_cmd_auto", raise_interrupt)
    code = cli_mod.main(["--no-llm"])
    out = capsys.readouterr().out
    assert code == 130
    assert "İptal edildi." in out


def test_single_garanti_102_does_not_automatch_akbank_statement(tmp_path: Path) -> None:
    chart = ChartOfAccounts([AccountInfo(code="102.01.001", name="GARANTI TL", currency="TRY")])
    akbank_stmt = tmp_path / "akbank_ekstre.csv"
    akbank_stmt.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")

    auto_match, candidates = match_bank_account_candidates(akbank_stmt, chart)
    assert auto_match is None
    assert [acc.code for acc in candidates] == ["102.01.001"]


def test_same_bank_currency_disambiguation_and_digit_priority(tmp_path: Path) -> None:
    chart_ambig = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VAKIFBANK TL 11111111", currency="TRY"),
            AccountInfo(code="102.01.002", name="VAKIFBANK TL 22222222", currency="TRY"),
        ]
    )
    stmt_no_num = tmp_path / "vakifbank_ekstre.csv"
    stmt_no_num.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")
    auto_match, _ = match_bank_account_candidates(stmt_no_num, chart_ambig)
    assert auto_match is None

    stmt_with_num = tmp_path / "vakifbank_22222222.csv"
    stmt_with_num.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")
    auto_digit, _ = match_bank_account_candidates(stmt_with_num, chart_ambig)
    assert auto_digit is not None
    assert auto_digit.code == "102.01.002"

    chart_tl_usd = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VAKIFBANK TL", currency="TRY"),
            AccountInfo(code="102.01.002", name="VAKIFBANK USD", currency="USD"),
        ]
    )
    auto_curr, _ = match_bank_account_candidates(stmt_no_num, chart_tl_usd)
    assert auto_curr is not None
    assert auto_curr.code == "102.01.001"


def test_mizan_currency_detection_and_strict_matching(tmp_path: Path) -> None:
    from bank2luca.chart import detect_currency_with_flag

    assert detect_currency_with_flag("VAKIFBANK DOLAR") == ("USD", True)
    assert detect_currency_with_flag("VAKIFBANK ABD DOLARI") == ("USD", True)
    assert detect_currency_with_flag("HALKBANK AVRO HESABI") == ("EUR", True)
    assert detect_currency_with_flag("ZIRAAT STERLİN") == ("GBP", True)
    # Alt string yanlış pozitifi olmamalı
    assert detect_currency_with_flag("OTEL KONAKLAMA") == ("TRY", False)
    assert detect_currency_with_flag("DOLARLAR TICARET") == ("TRY", False)

    # (a) AKBANK TL ve AKBANK USD -> USD ekstre USD'ye, TL ekstre TL'ye otomatik eşleşir
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.001", name="AKBANK TL", currency="TRY", currency_explicit=True
            ),
            AccountInfo(
                code="102.01.002", name="AKBANK USD", currency="USD", currency_explicit=True
            ),
        ]
    )
    akbank_usd = tmp_path / "akbank_usd.csv"
    akbank_usd.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")
    akbank_tl = tmp_path / "akbank_tl.csv"
    akbank_tl.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")

    m_usd, _ = match_bank_account_candidates(akbank_usd, chart)
    m_tl, _ = match_bank_account_candidates(akbank_tl, chart)
    assert m_usd is not None and m_usd.code == "102.01.002"
    assert m_tl is not None and m_tl.code == "102.01.001"

    # (b) Sadece etiketsiz/TRY AKBANK varken USD ekstre buna otomatik eşleşmemeli
    only_try = ChartOfAccounts([AccountInfo(code="102.01.001", name="AKBANK", currency="TRY")])
    m_none, _ = match_bank_account_candidates(akbank_usd, only_try)
    assert m_none is None

    # (d) Hesap no eşleşse bile ekstre TRY ve mizan USD ise çelişkiden dolayı otomatik seçilmemeli
    conflict_chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.009",
                name="AKBANK USD 77889900",
                currency="USD",
                currency_explicit=True,
            )
        ]
    )
    conflict_stmt = tmp_path / "akbank_77889900_tl.csv"
    conflict_stmt.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")
    m_conflict, cands = match_bank_account_candidates(conflict_stmt, conflict_chart)
    assert m_conflict is None
    assert [c.code for c in cands] == ["102.01.009"]


def test_closed_accounts_excluded_from_matching_search_and_menu(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from bank2luca.chart import is_closed_account

    assert is_closed_account("Kapalı - Vakıfbank USD") is True
    assert is_closed_account("KPL - Akbank TL") is True
    assert is_closed_account("KPL. Garanti") is True
    assert is_closed_account("AKPLAZA LTD.") is False
    assert is_closed_account("KAPALILAR TIC.") is False

    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.001",
                name="Kapalı - Vakıfbank USD",
                currency="USD",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.01.002",
                name="Vakıfbank USD",
                currency="USD",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.01.003",
                name="KPL - Akbank TL",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.01.004",
                name="Akbank TL Hesap 1",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.01.005",
                name="Akbank TL Hesap 2",
                currency="TRY",
                currency_explicit=True,
            ),
        ]
    )
    # Doğrudan kod erişimi hâlâ çalışmalı
    assert chart.get("102.01.001") is not None
    # Cari aramada kapalı hesap görünmemeli
    assert [a.code for a in chart.search("Vakıfbank USD")] == ["102.01.002"]
    assert all("KPL" not in a.name for a in chart.search("Akbank"))

    # (a) Kapalı dışlanınca kalan tek açık Vakıfbank USD sormadan seçilmeli
    vb_usd = tmp_path / "vakifbank_usd.csv"
    vb_usd.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")
    auto_vb, vb_cands = match_bank_account_candidates(vb_usd, chart)
    assert auto_vb is not None and auto_vb.code == "102.01.002"
    assert "102.01.001" not in [c.code for c in vb_cands]

    # Menü yalnızca ilgili bankanın açık ve uyumlu adaylarını listelemeli
    ak_ambig = tmp_path / "akbank_tl.csv"
    ak_ambig.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")
    monkeypatch.setattr(cli_mod.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(cli_mod.console, "input", lambda _p: "1")
    chosen = cli_mod._prompt_bank_account_code("", statement_path=ak_ambig, chart=chart)
    out = capsys.readouterr().out
    assert chosen == "102.01.004"
    assert "102.01.003" not in out
    assert "102.01.002" not in out
    assert "Listede yoksa doğrudan 102.* kodu yazabilirsiniz." in out


def test_masked_iban_and_account_suffix_matching(tmp_path: Path) -> None:
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.03.0001",
                name="304914 Akbank İsk. TR86**914 Vadesiz TL",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.03.0002",
                name="Akbank İsk TR70**864 Vadesiz TL",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.04.0001",
                name="İşbank TL TR00*173 Vadesiz",
                currency="TRY",
                currency_explicit=True,
            ),
        ]
    )

    # (b) Üst bilgisinde TR700004600000000000000864 geçen Akbank ekstresi -> 102.03.0002
    akbank_csv = tmp_path / "Akbank Hesap Hareketleri (1).csv"
    akbank_csv.write_text(
        "\n".join(
            [
                "Şube;0001;",
                "IBAN;TR70 0004 6000 0000 0000 0008 64;",
                "Tarih;Tutar;Bakiye;Açıklama;",
                "2026-10-01-10.00.00.000000;100,00;100,00;Test;",
            ]
        ),
        encoding="utf-8-sig",
    )
    matched_ak, _ = match_bank_account_candidates(akbank_csv, chart)
    assert matched_ak is not None
    assert matched_ak.code == "102.03.0002"

    # (c) TR00*173 maskeli IBAN ile ...44440000173... içeren İşbank ekstresi -> 102.04.0001
    isbank_csv = tmp_path / "SY_20260810_44440000173_HesapOzeti.csv"
    isbank_csv.write_text("Tarih;Açıklama;Tutar\n01.10.2026;Test;100,00\n", encoding="utf-8")
    matched_is, _ = match_bank_account_candidates(isbank_csv, chart)
    assert matched_is is not None
    assert matched_is.code == "102.04.0001"


def test_transaction_row_virman_iban_never_overrides_own_account(tmp_path: Path) -> None:
    """Hareket satırındaki karşı virman IBAN'ı dosyanın kendi 102 hesabını ezmemeli."""
    from bank2luca.chart import extract_statement_bank_cache_key

    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.06.0002",
                name="Vakıfbank TL TR00**9333 333333",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.06.0101",
                name="Vakıfbank TL 111111",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.06.1002",
                name="Vakıfbank USD 222222",
                currency="USD",
                currency_explicit=True,
            ),
        ]
    )

    # 1) ...111111.xlsx hareket satırında TR00...9333 virman IBAN'ı geçiyor -> 102.06.0101 kalmalı
    xlsx_try = tmp_path / "SY_20261204_1930_00150000000111111.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["VakıfBank Hesap Özeti"])
    ws.append(["Hareket Tarihi", "B/A", "Tutar", "Açıklama"])
    ws.append(
        [
            "04.12.2026",
            "B",
            1000.0,
            "TR00 0001 5000 0000 0000 0093 33 nolu hesaba şirket içi virman",
        ]
    )
    wb.save(xlsx_try)

    matched_try, _ = match_bank_account_candidates(xlsx_try, chart)
    assert matched_try is not None
    assert matched_try.code == "102.06.0101"
    assert extract_statement_bank_cache_key(xlsx_try) == "acct:00150000000111111"

    # 2) ...222222.xlsx (USD) hareket satırında TR00...9333 geçiyor -> 102.06.1002 kalmalı
    xlsx_usd = tmp_path / "SY_20261204_1931_00150000000222222.xlsx"
    wb2 = Workbook()
    ws2 = wb2.active
    assert ws2 is not None
    ws2.append(["VakıfBank Hesap Özeti"])
    ws2.append(["Para Birimi", "USD"])
    ws2.append(["Hareket Tarihi", "B/A", "Tutar", "Açıklama"])
    ws2.append(
        [
            "04.12.2026",
            "B",
            500.0,
            "TR00 0001 5000 0000 0000 0093 33 nolu TL hesaba döviz satış",
        ]
    )
    wb2.save(xlsx_usd)

    matched_usd, _ = match_bank_account_candidates(xlsx_usd, chart)
    assert matched_usd is not None
    assert matched_usd.code == "102.06.1002"
    assert extract_statement_bank_cache_key(xlsx_usd) == "acct:00150000000222222"

    # 3) Jenerik banka adı cache anahtarı başka alt hesaba taşmamalı
    generic_file = tmp_path / "vakifbank.xlsx"
    wb3 = Workbook()
    ws3 = wb3.active
    assert ws3 is not None
    ws3.append(["Hareket Tarihi", "B/A", "Tutar", "Açıklama"])
    ws3.append(["04.12.2026", "A", 100.0, "Test"])
    wb3.save(generic_file)

    learned = {"stem:vakifbank": "102.06.0002"}
    matched_gen, _ = match_bank_account_candidates(generic_file, chart, learned_bank_map=learned)
    assert matched_gen is None
