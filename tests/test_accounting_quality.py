"""Genel muhasebe kalitesi, temizlik, güvenlik filtreleri ve virman testleri (sentetik)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from openpyxl import load_workbook

import bank2luca.auto_discover as discover_mod
from bank2luca.chart import ChartOfAccounts, is_closed_account
from bank2luca.llm_client import OllamaClient
from bank2luca.memory import MemoryStore
from bank2luca.models import AccountInfo, MatchDecision, StatementRow
from bank2luca.pipeline import IntraCompanyTransferRegistry, run_statement_pipeline
from bank2luca.sanitizer import build_clean_description, extract_fx_exchange_details
from bank2luca.workspace import WorkspacePaths, load_profile


def test_a_prepass_cleans_vakif_and_yapikredi_refund_descriptions() -> None:
    vakif_raw = (
        "12.08.2026 tarihli 99887766 sorgu no'lu ORNEK SIRKET A.S. hesabından "
        "Türkiye Garanti Bankası A.Ş. YILDIZ TEKNOLOJI LTD. hesabına giden FAST"
    )
    party, clean = build_clean_description(
        vakif_raw,
        own_company="ORNEK SIRKET A.S.",
        direction="out",
    )
    assert "YILDIZ TEKNOLOJI" in party
    assert clean.startswith("YILDIZ TEKNOLOJI")
    assert "sorgu no" not in clean.lower()
    assert "Garanti" not in clean

    refund_raw = (
        "123456 Sorgu Nolu MEHMET ORNEK tarafına hesabına giden işlemin iadesi / YAPI VE KRED"
    )
    r_party, r_clean = build_clean_description(
        refund_raw,
        own_company="ORNEK SIRKET A.S.",
        direction="in",
    )
    assert r_party == "MEHMET ORNEK"
    assert r_clean.startswith("MEHMET ORNEK")
    assert "iadesi" in r_clean.lower()


def test_b_linux_xls_conversion_and_dry_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    xls_file = tmp_path / "isbank_ozet.xls"
    xls_file.write_bytes(b"fake biff")
    already_converted = tmp_path / "Converted_to_xlsx_eski.xls"
    already_converted.write_bytes(b"old")

    monkeypatch.setattr(discover_mod.sys, "platform", "linux")
    monkeypatch.setattr(discover_mod.shutil, "which", lambda _name: "/usr/bin/libreoffice")

    run_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        run_calls.append(list(cmd))
        # Çıkış xlsx dosyasını üret
        Path(cmd[-1]).with_suffix(".xlsx").write_bytes(b"fake xlsx")
        return object()

    monkeypatch.setattr(discover_mod.subprocess, "run", fake_run)

    # --dry-run dosya değiştirmemeli
    conv_dry, notes_dry = discover_mod.convert_xls_files(tmp_path, dry_run=True)
    assert conv_dry == []
    assert run_calls == []
    assert xls_file.exists()
    assert any("[DRY-RUN]" in n for n in notes_dry)

    # Normal mod dönüştürüp Converted_to_xlsx_ önekiyle yeniden adlandırmalı
    conv, _ = discover_mod.convert_xls_files(tmp_path, dry_run=False)
    assert conv == [tmp_path.resolve() / "isbank_ozet.xlsx"]
    assert not xls_file.exists()
    assert (tmp_path / "Converted_to_xlsx_isbank_ozet.xls").is_file()
    assert len(run_calls) == 1

    # İkinci taramada Converted_to_xlsx_ yoksayılmalı
    conv2, _ = discover_mod.convert_xls_files(tmp_path, dry_run=False)
    assert conv2 == []


def test_c_kpl_underscore_blocked_in_all_layers(tmp_path: Path) -> None:
    assert is_closed_account("KPL_VAKIFBANK TL") is True
    assert is_closed_account("KPL-ESKI CARI") is True
    assert is_closed_account("  Kapalı - Eski Hesap") is True
    assert is_closed_account("AKPLAZA LTD.") is False

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="ORNEK BANKA TL", currency="TRY"),
            AccountInfo(code="320.01.001", name="KPL_ESKI TEDARIKCI LTD.", currency="TRY"),
            AccountInfo(code="320.01.002", name="YENI TEDARIKCI LTD.", currency="TRY"),
        ]
    )
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart.save_cache(ws_paths.accounts_cache_path)

    mem = MemoryStore(ws_paths.memory_path)
    mem.learn("ESKI TEDARIKCI LTD. Odemesi", "320.01.001", direction="out")
    mem.save()
    assert (
        mem.lookup("ESKI TEDARIKCI LTD. Odemesi", direction="out", excluded_codes={"320.01.001"})
        is None
    )

    assert chart.match_counterpart("ESKI TEDARIKCI LTD.", direction="out") is None

    def llm_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma4:e4b"}]})
        return httpx.Response(
            200,
            json={"message": {"content": json.dumps({"account_code": "320.01.001"})}},
        )

    with httpx.Client(transport=httpx.MockTransport(llm_handler)) as hc:
        llm = OllamaClient(model="gemma4:e4b", client=hc)
        dec = llm.suggest_account(
            StatementRow(
                row_index=1,
                txn_date=date(2026, 12, 1),
                description="Eski Tedarikci",
                amount=Decimal("-100"),
                direction="out",
            ),
            [AccountInfo(code="320.01.001", name="KPL_ESKI TEDARIKCI LTD.")],
        )
    assert dec is None


def test_d_strong_chart_overrides_noisy_cache(tmp_path: Path) -> None:
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VAKIFBANK TL", currency="TRY"),
            AccountInfo(code="336.01.010", name="AHMET KAYA", currency="TRY"),
            AccountInfo(code="320.09.099", name="ALAKASIZ FIRMA LTD.", currency="TRY"),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    mem = MemoryStore(ws_paths.memory_path)
    # Eski gürültülü kayıt farklı cariye işaret ediyor
    mem.learn("AHMET KAYA Odemesi", "320.09.099", direction="out")
    mem.save()

    stmt = tmp_path / "kisi.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar\n10.12.2026;AHMET KAYA ödemesi;-500,00\n", encoding="utf-8"
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.001",
    )
    assert res.layer_counts["CHART"] == 1
    wb = load_workbook(res.luca_output_path)
    ws = wb[wb.sheetnames[0]]
    assert ws.cell(row=3, column=4).value == "336.01.010"


def test_e_bank_fee_never_uses_personnel_770_brut_ucretler(tmp_path: Path) -> None:
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VAKIFBANK TL", currency="TRY"),
            AccountInfo(code="770.01.001", name="Brüt Ücretler", currency="TRY"),
            AccountInfo(
                code="770.02.0010",
                name="Banka Havale Eft Komisyon Giderleri",
                currency="TRY",
            ),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "masraf.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar\n10.12.2026;TAAHHÜDE UYMAMA ÜCRETİ VE BSMV;-85,00\n",
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.001",
    )
    assert res.layer_counts["RULE"] == 1
    wb = load_workbook(res.luca_output_path)
    ws = wb[wb.sheetnames[0]]
    assert ws.cell(row=3, column=4).value == "770.02.0010"


def test_f_interest_income_642_withholding_193_and_kmh_780(tmp_path: Path) -> None:
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VAKIFBANK TL", currency="TRY"),
            AccountInfo(code="642.01.001", name="Mevduat Faiz Gelirleri", currency="TRY"),
            AccountInfo(code="193.01.001", name="Peşin Ödenen Vergi Stopaj", currency="TRY"),
            AccountInfo(code="780.01.001", name="Vakıfbank Finansman Faiz Gideri", currency="TRY"),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "faiz.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "10.12.2026;Vadeli Mevduat Temdit Faiz Geliri;1.000,00",
                "10.12.2026;Vadeli Faiz Stopaj Kesintisi;-150,00",
                "11.12.2026;Vakıfbank Ek Hesap KMH Faiz;-75,00",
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
    wb = load_workbook(res.luca_output_path)
    ws = wb[wb.sheetnames[0]]
    assert ws.cell(row=3, column=4).value == "642.01.001"
    assert ws.cell(row=5, column=4).value == "193.01.001"
    assert ws.cell(row=7, column=4).value == "780.01.001"


def test_g_masked_credit_card_payment_maps_to_300(tmp_path: Path) -> None:
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="VAKIFBANK TL", currency="TRY"),
            AccountInfo(code="102.02.001", name="AKBANK TL", currency="TRY"),
            AccountInfo(code="300.01.1234", name="Kredi Kartı Borçları 1234", currency="TRY"),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "kart.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar\n12.12.2026;DİĞR 0000********1234 D.BED;-2.500,00\n",
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.001",
    )
    wb = load_workbook(res.luca_output_path)
    ws = wb[wb.sheetnames[0]]
    assert ws.cell(row=3, column=4).value == "300.01.1234"


def test_h_fx_exchange_description_matches_masked_102_with_own_rate(tmp_path: Path) -> None:
    desc = (
        "TR810001500000000000000111 hesabından TR560001500000000000000222 hesabına "
        "döviz satış (2219,11 USD (102022,96 TL karşılığı)) (İşlem Kuru : 45,97472)"
    )
    details = extract_fx_exchange_details(desc)
    assert details is not None
    assert details["fx_amount"] == Decimal("2219.11")
    assert details["tl_amount"] == Decimal("102022.96")
    assert details["exchange_rate"] == Decimal("45.97472")

    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.06.0001",
                name="VAKIFBANK USD TR81**111",
                currency="USD",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.06.0002",
                name="VAKIFBANK TL TR56**222",
                currency="TRY",
                currency_explicit=True,
            ),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "fx_deal.csv"
    stmt.write_text(
        f"Tarih;Açıklama;Tutar;Para Birimi\n12.12.2026;{desc};-2.219,11;USD\n",
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.06.0001",
    )
    wb = load_workbook(res.luca_output_path)
    ws = wb[wb.sheetnames[0]]
    assert ws.cell(row=2, column=9).value == 102022.96
    assert ws.cell(row=3, column=4).value == "102.06.0002"
    assert ws.cell(row=3, column=8).value == 102022.96
    assert ws.cell(row=3, column=12).value is None


def test_i_usd_statement_locks_currency_never_books_try_cari(tmp_path: Path) -> None:
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.01.002", name="AKBANK USD", currency="USD", currency_explicit=True
            ),
            AccountInfo(code="120.01.001", name="ORNEK MUSTERI A.S.", currency="TRY"),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "usd_lock.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar;Para Birimi\n12.12.2026;ORNEK MUSTERI A.S. Kur: 35,00;100,00;USD\n",
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.002",
    )
    luca_wb = load_workbook(res.luca_output_path)
    luca_ws = luca_wb[luca_wb.sheetnames[0]]
    assert luca_ws.cell(row=3, column=4).value != "120.01.001"
    rev_wb = load_workbook(res.review_report_path)
    rev_ws = rev_wb["Inceleme_Raporu"]
    assert rev_ws.cell(row=2, column=12).value == "EVET"
    assert "TRY cariye otomatik aktarılmadı" in str(rev_ws.cell(row=2, column=13).value)


def test_j_intra_company_virman_skips_duplicate_voucher(tmp_path: Path) -> None:
    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="BANKA A", currency="TRY"),
            AccountInfo(code="102.01.002", name="BANKA B", currency="TRY"),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    mem = MemoryStore(ws_paths.memory_path)
    mem.learn("Virman Banka Beta", "102.01.002", direction="out")
    mem.learn("Virman Banka Alfa", "102.01.001", direction="in")
    mem.save()

    s1 = tmp_path / "banka_a.csv"
    s1.write_text(
        "Tarih;Açıklama;Tutar\n12.12.2026;Virman Banka Beta;-5.000,00\n", encoding="utf-8"
    )
    s2 = tmp_path / "banka_b.csv"
    s2.write_text("Tarih;Açıklama;Tutar\n12.12.2026;Virman Banka Alfa;5.000,00\n", encoding="utf-8")

    registry = IntraCompanyTransferRegistry()
    r1 = run_statement_pipeline(
        statement_path=s1,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.001",
        virman_registry=registry,
    )
    r2 = run_statement_pipeline(
        statement_path=s2,
        profile=load_profile("signed_amount", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.01.002",
        virman_registry=registry,
    )
    assert r1.voucher_line_count == 2
    assert r1.skipped_virman_count == 0
    assert r2.voucher_line_count == 0
    assert r2.skipped_virman_count == 1
    rev_wb = load_workbook(r2.review_report_path)
    rev_ws = rev_wb["Inceleme_Raporu"]
    assert "Mükerrer şirket içi virman atlandı" in str(rev_ws.cell(row=2, column=13).value)


def test_k_refund_yapi_kredi_rejected_from_400_loan_by_post_llm_guard(tmp_path: Path) -> None:
    from bank2luca.pipeline import _validate_post_llm_decision

    chart = ChartOfAccounts(
        [
            AccountInfo(code="400.01.001", name="Yapı Kredi Uzun Vadeli Kredi"),
            AccountInfo(code="335.01.001", name="Personele Borçlar"),
        ]
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 12),
        description="12345 Sorgu Nolu MEHMET ORNEK tarafına giden işlemin iadesi / YAPI VE KRED",
        amount=Decimal("8500.00"),
        direction="in",
    )
    bad_loan = MatchDecision(
        account_code="400.01.001",
        account_name="Yapı Kredi Uzun Vadeli Kredi",
        source="llm",
        confidence=0.8,
        reason="wrong",
    )
    assert _validate_post_llm_decision(row, bad_loan, chart) is None

    good_335 = MatchDecision(
        account_code="335.01.001",
        account_name="Personele Borçlar",
        source="llm",
        confidence=0.8,
        reason="refund",
    )
    assert _validate_post_llm_decision(row, good_335, chart) is not None


def test_l_pos_sales_bank_scoped_108_and_pos_maintenance_780_zero_llm(tmp_path: Path) -> None:
    """Banka-bazlı POS satış (108.*) ve POS yazılım/donanım bakım (780.* ÖKC) 0 LLM çözülür."""
    from bank2luca.rules_engine import match_generic_accounting_rule

    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Akbank Vadesiz TL", currency="TRY"),
            AccountInfo(code="102.02.001", name="VakıfBank Vadesiz TL", currency="TRY"),
            AccountInfo(code="108.01.001", name="Akbank POS Alacakları", currency="TRY"),
            AccountInfo(code="108.02.001", name="VakıfBank POS Alacakları", currency="TRY"),
            AccountInfo(
                code="770.02.001", name="Banka Komisyon ve Masraf Giderleri", currency="TRY"
            ),
            AccountInfo(code="780.01.001", name="ÖKC Hizmet Bedeli", currency="TRY"),
        ]
    )
    chart.save_cache(ws.accounts_cache_path)

    # 1) VakıfBank POS satış satırı -> VakıfBank 108.02.001 (Akbank 108.01.001 DEĞİL!)
    vakif_pos_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 14),
        description="000123456 nolu pos ve batchinin satış işlemleri",
        amount=Decimal("45000.00"),
        direction="in",
    )
    dec_vakif = match_generic_accounting_rule(
        vakif_pos_row,
        chart,
        bank_account_code="102.02.001",
    )
    assert dec_vakif is not None
    assert dec_vakif.account_code == "108.02.001"
    assert dec_vakif.rule_id == "pos_collection_108"
    assert dec_vakif.review_required is False

    # 2) Akbank ekstresinde aynı tip POS satış -> Akbank 108.01.001
    akbank_pos_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 12, 14),
        description="000987654 nolu pos ve batchinin satış işlemleri",
        amount=Decimal("12000.00"),
        direction="in",
    )
    dec_akbank = match_generic_accounting_rule(
        akbank_pos_row,
        chart,
        bank_account_code="102.01.001",
    )
    assert dec_akbank is not None
    assert dec_akbank.account_code == "108.01.001"
    assert dec_akbank.review_required is False

    # 3) POS bakım/yazılım/donanım ücreti (ÇIKIŞ) -> 780.01.001 ÖKC Hizmet Bedeli
    maint_row = StatementRow(
        row_index=3,
        txn_date=date(2026, 12, 14),
        description="000123456 POS Yazılım Donanım Bakım Ücreti",
        amount=Decimal("-1250.00"),
        direction="out",
    )
    dec_maint = match_generic_accounting_rule(
        maint_row,
        chart,
        bank_account_code="102.02.001",
    )
    assert dec_maint is not None
    assert dec_maint.account_code == "780.01.001"
    assert dec_maint.rule_id == "pos_maintenance_fee"
    assert dec_maint.review_required is False

    # 4) Pipeline üzerinden uçtan uca 0 LLM doğrulaması
    class _FailIfCalledLlm:
        warning = ""
        llm_calls = 0
        llm_prompt_tokens = 0
        llm_completion_tokens = 0
        llm_total_tokens = 0

        def reset_stats(self) -> None:
            return None

        def suggest_account(self, *_args: object, **_kwargs: object) -> None:
            raise AssertionError("LLM çağrılmamalıydı!")

    stmt = tmp_path / "vakif_pos.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "14.12.2026;000123456 nolu pos ve batchinin satış işlemleri;45.000,00",
                "14.12.2026;000123456 POS Yazılım Donanım Bakım Ücreti;-1.250,00",
            ]
        ),
        encoding="utf-8-sig",
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("signed_amount", workspace=ws),
        workspace=ws,
        bank_account_code="102.02.001",
        llm_client=_FailIfCalledLlm(),  # type: ignore[arg-type]
    )
    assert res.llm_used == 0
    assert res.unmatched_count == 0
    assert res.matched_count == 2
    assert res.review_count == 0

    # 5) Mizanda ÖKC/POS bakım hesabı yoksa mevcut 770.* banka masrafına düşer
    chart_no_okc = ChartOfAccounts(
        [
            AccountInfo(code="102.02.001", name="VakıfBank Vadesiz TL", currency="TRY"),
            AccountInfo(
                code="770.02.001", name="Banka Komisyon ve Masraf Giderleri", currency="TRY"
            ),
        ]
    )
    dec_fallback = match_generic_accounting_rule(
        maint_row,
        chart_no_okc,
        bank_account_code="102.02.001",
    )
    assert dec_fallback is not None
    assert dec_fallback.account_code == "770.02.001"
    assert dec_fallback.rule_id == "bank_fee_770"
