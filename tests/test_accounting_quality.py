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
            AccountInfo(code="300.01.6321", name="Kredi Kartı Borçları 6321", currency="TRY"),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "kart.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar\n12.12.2026;DİĞR 9792********6321 D.BED;-2.500,00\n",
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
    assert ws.cell(row=3, column=4).value == "300.01.6321"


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


def test_time_deposit_open_temdit_withholding_and_cross_bank_guard() -> None:
    from bank2luca.pipeline import _validate_post_llm_decision
    from bank2luca.rules_engine import match_generic_accounting_rule

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.05.001", name="QNB Vadesiz TL", currency="TRY"),
            AccountInfo(code="102.05.002", name="QNB Vadeli TL", currency="TRY"),
            AccountInfo(code="642.01.001", name="Mevduat Faiz Gelirleri", currency="TRY"),
            AccountInfo(code="193.01.001", name="Peşin Ödenen Vergi Stopaj", currency="TRY"),
            AccountInfo(code="780.01.001", name="Akbank Ek Hesap Faizi", currency="TRY"),
        ]
    )

    open_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 1),
        description="VADELİ HESAP ACILISI",
        amount=Decimal("50000.00"),
        direction="in",
        currency="TRY",
    )
    open_dec = match_generic_accounting_rule(open_row, chart, bank_account_code="102.05.002")
    assert open_dec is not None
    assert open_dec.account_code == "102.05.001"
    assert open_dec.review_required is False

    temdit_in = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 31),
        description="VADELİ HESAP TEMDİT | FAİZ ORANI: 36.35",
        amount=Decimal("1593.42"),
        direction="in",
        currency="TRY",
    )
    in_dec = match_generic_accounting_rule(temdit_in, chart, bank_account_code="102.05.002")
    assert in_dec is not None
    assert in_dec.account_code == "642.01.001"
    assert in_dec.source == "rule"
    assert in_dec.review_required is False

    temdit_out = StatementRow(
        row_index=3,
        txn_date=date(2026, 8, 31),
        description="VADELİ HESAP TEMDİT | FAİZ ORANI: 36.35",
        amount=Decimal("-278.85"),
        direction="out",
        currency="TRY",
    )
    out_dec = match_generic_accounting_rule(temdit_out, chart, bank_account_code="102.05.002")
    assert out_dec is not None
    assert out_dec.account_code == "193.01.001"
    assert out_dec.source == "rule"
    assert out_dec.review_required is False

    wrong_bank_llm = MatchDecision(
        account_code="780.01.001",
        account_name="Akbank Ek Hesap Faizi",
        source="llm",
        confidence=0.85,
        reason="Faiz",
    )
    assert (
        _validate_post_llm_decision(
            temdit_out,
            wrong_bank_llm,
            chart,
            bank_account_code="102.05.002",
        )
        is None
    )


def test_garanti_non_leaf_ban_loan_number_and_masked_card() -> None:
    from bank2luca.pipeline import _validate_post_llm_decision
    from bank2luca.rules_engine import match_generic_accounting_rule

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Garanti Vadesiz TL"),
            AccountInfo(code="300", name="Banka Kredileri"),
            AccountInfo(code="300.01", name="Kısa Vadeli Krediler"),
            AccountInfo(code="300.01.0001", name="Garanti Rotatif Kredi"),
            AccountInfo(code="309.01.0001", name="Garanti Kredi Kartı 6321"),
            AccountInfo(code="400.02.0005", name="Garanti Ticari Kredi 8198981"),
        ]
    )

    # (a) Alt hesapları olan 300 ana hesabı search() listesine girmez ve LLM önerisi reddedilir
    search_codes = [a.code for a in chart.search("Banka Kredileri")]
    assert "300" not in search_codes
    assert "300.01" not in search_codes

    dummy_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 20),
        description="Kredi Ödemesi",
        amount=Decimal("-10000.00"),
        direction="out",
    )
    non_leaf_dec = MatchDecision(
        account_code="300",
        account_name="Banka Kredileri",
        source="llm",
        confidence=0.9,
        reason="Grup hesabı",
    )
    assert _validate_post_llm_decision(dummy_row, non_leaf_dec, chart) is None

    # (b) Kredi numarası ile deterministik 400.02.0005 (0 LLM, review_required=False)
    loan_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 21),
        description="Kredi Tahsilatı 00084 / 8198981",
        amount=Decimal("-45000.00"),
        direction="out",
    )
    loan_dec = match_generic_accounting_rule(loan_row, chart, bank_account_code="102.01.001")
    assert loan_dec is not None
    assert loan_dec.account_code == "400.02.0005"
    assert loan_dec.source == "rule"
    assert loan_dec.review_required is False

    # (c) Maskeli kredi kartı çıkışı 102.* yerine 309.* kart hesabına gider; 102.* reddedilir
    card_row = StatementRow(
        row_index=3,
        txn_date=date(2026, 8, 22),
        description="DİĞR 9792********6321 26/04/30 00 D.BED",
        amount=Decimal("-12500.00"),
        direction="out",
    )
    card_dec = match_generic_accounting_rule(card_row, chart, bank_account_code="102.01.001")
    assert card_dec is not None
    assert card_dec.account_code == "309.01.0001"
    assert card_dec.source == "rule"

    bad_card_102 = MatchDecision(
        account_code="102.01.001",
        account_name="Garanti Vadesiz TL",
        source="llm",
        confidence=0.8,
        reason="wrong",
    )
    assert _validate_post_llm_decision(card_row, bad_card_102, chart) is None


def test_vakifbank_strict_name_match_group_ban_fee_reversal_tax_and_dashed_tcmb(
    tmp_path: Path,
) -> None:
    from bank2luca.pipeline import _partition_reversal_pairs, _validate_post_llm_decision
    from bank2luca.rules_engine import match_generic_accounting_rule, match_self_company_virman

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.06", name="VakıfBank Grup Hesabı", currency="TRY"),
            AccountInfo(code="102.06.0002", name="VakıfBank Vadesiz TL", currency="TRY"),
            AccountInfo(code="102.07.0001", name="Vakıf Katılım TL", currency="TRY"),
            AccountInfo(code="120.01.001", name="Ali Aydoğan", currency="TRY"),
            AccountInfo(code="120.01.002", name="MEHMET ÖZTÜRK", currency="TRY"),
            AccountInfo(code="120.01.003", name="Bayram Yıldırım", currency="TRY"),
            AccountInfo(code="190.01.001", name="Devreden KDV", currency="TRY"),
            AccountInfo(code="770.02.005", name="Banka Masraf ve Komisyon", currency="TRY"),
        ]
    )

    # 1) Sadece ilk ad veya sadece soyad eşleşmesi post-LLM'de kesin reddedilir
    bad_pairs = [
        ("ALİ KARA ödeme", "120.01.001", "Ali Aydoğan"),
        ("MEHMET HANÇER ödeme", "120.01.002", "MEHMET ÖZTÜRK"),
        ("MESUT YILDIRIM ödeme", "120.01.003", "Bayram Yıldırım"),
    ]
    for desc, code, acc_name in bad_pairs:
        row = StatementRow(
            row_index=1,
            txn_date=date(2026, 8, 25),
            description=desc,
            amount=Decimal("-1000.00"),
            direction="out",
        )
        llm_dec = MatchDecision(
            account_code=code,
            account_name=acc_name,
            source="llm",
            confidence=0.75,
            reason="isim benziyor",
        )
        assert _validate_post_llm_decision(row, llm_dec, chart) is None, desc

    # 2) 102.06 ara/grup hesabı aday listesine girmez ve LLM önerisi reddedilir
    assert "102.06" not in [a.code for a in chart.search("VakıfBank")]
    grp_dec = MatchDecision(
        account_code="102.06",
        account_name="VakıfBank Grup Hesabı",
        source="llm",
        confidence=0.8,
        reason="grup",
    )
    assert _validate_post_llm_decision(row, grp_dec, chart) is None

    # 3) FAST ÜCRETİ İPTALİ (GİRİŞ): karşılığı varsa reversal_pair, yoksa 770.*
    fee_out = StatementRow(
        row_index=10,
        txn_date=date(2026, 8, 26),
        description="FAST Ücreti Kesintisi",
        amount=Decimal("-12.00"),
        direction="out",
    )
    fee_in = StatementRow(
        row_index=11,
        txn_date=date(2026, 8, 26),
        description="FAST ÜCRETİ İŞLEM İPTALİ",
        amount=Decimal("12.00"),
        direction="in",
    )
    pending, skipped = _partition_reversal_pairs([fee_out, fee_in], "102.06.0002")
    assert pending == []
    assert len(skipped) == 2
    assert {d.source for _, d in skipped} == {"reversal_pair"}

    orphan_dec = match_generic_accounting_rule(fee_in, chart, bank_account_code="102.06.0002")
    assert orphan_dec is not None
    assert orphan_dec.account_code == "770.02.005"

    # 4) Vergi Dairesi (ÇIKIŞ) asla 190.* Devreden KDV olamaz
    tax_row = StatementRow(
        row_index=12,
        txn_date=date(2026, 8, 26),
        description="Dörtyol Vergi Dairesi Ödemesi",
        amount=Decimal("-5000.00"),
        direction="out",
    )
    bad_190 = MatchDecision(
        account_code="190.01.001",
        account_name="Devreden KDV",
        source="llm",
        confidence=0.7,
        reason="vergi",
    )
    assert _validate_post_llm_decision(tax_row, bad_190, chart) is None

    # 5) 3. parti kişi adı varken 102.* önerisi reddedilir
    person_row = StatementRow(
        row_index=13,
        txn_date=date(2026, 8, 26),
        description="MUSTAFA YILDIRIM gelen transfer",
        amount=Decimal("2500.00"),
        direction="in",
        counterparty="MUSTAFA YILDIRIM",
    )
    bad_102 = MatchDecision(
        account_code="102.07.0001",
        account_name="Vakıf Katılım TL",
        source="llm",
        confidence=0.7,
        reason="virman",
    )
    assert (
        _validate_post_llm_decision(
            person_row,
            bad_102,
            chart,
            own_company_name="ORNEK SANAYI A.S.",
        )
        is None
    )

    # 6) -0210-90001- TCMB banka kodu + kendi şirketimiz -> Vakıf Katılım 102.07.0001
    tcmb_row = StatementRow(
        row_index=14,
        txn_date=date(2026, 8, 26),
        description="-0210-90001-999999 ORNEK DEMIR SANAYI TICARET A.S.",
        amount=Decimal("20000.00"),
        direction="in",
        currency="TRY",
    )
    virman_dec = match_self_company_virman(
        tcmb_row,
        chart,
        own_company_name="ORNEK DEMIR SANAYI TICARET A.S.",
        bank_account_code="102.06.0002",
    )
    assert virman_dec is not None
    assert virman_dec.account_code == "102.07.0001"
    assert virman_dec.rule_id == "self_company_virman"


def test_post_llm_sector_overlap_fixed_assets_and_next_day_refund_pair() -> None:
    """Sektör kelimesiyle cari uydurma, GİRİŞ->254/255/257 ve ±1 gün iade çifti testleri."""
    from bank2luca.pipeline import _partition_reversal_pairs, _validate_post_llm_decision

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Örnek Banka TL", currency="TRY"),
            AccountInfo(code="120.01.010", name="KUZEY LOJISTIK NAK A.S.", currency="TRY"),
            AccountInfo(code="254.01.001", name="Taşıtlar", currency="TRY"),
            AccountInfo(code="255.01.001", name="Demirbaşlar", currency="TRY"),
            AccountInfo(code="257.01.001", name="Birikmiş Amortismanlar", currency="TRY"),
        ]
    )

    # 1) Kendi şirketimiz + genel sektör kelimesi ("LOJİSTİK", "NAK") -> 120.* reddedilir
    sector_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 27),
        description="ORNEK LOJISTIK METALURJI A.S. KUZEY LOJISTIK NAK odeme",
        amount=Decimal("-3000.00"),
        direction="out",
    )
    sector_llm = MatchDecision(
        account_code="120.01.010",
        account_name="KUZEY LOJISTIK NAK A.S.",
        source="llm",
        confidence=0.72,
        reason="lojistik benzeri",
    )
    assert (
        _validate_post_llm_decision(
            sector_row,
            sector_llm,
            chart,
            own_company_name="ORNEK LOJISTIK METALURJI A.S.",
        )
        is None
    )

    # 2) GİRİŞ satırlarında 254/255/257 sabit kıymet / amortisman önerisi reddedilir
    in_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 27),
        description="Gelen tahsilat",
        amount=Decimal("1000.00"),
        direction="in",
    )
    for bad_code, bad_name in (
        ("254.01.001", "Taşıtlar"),
        ("255.01.001", "Demirbaşlar"),
        ("257.01.001", "Birikmiş Amortismanlar"),
    ):
        assert (
            _validate_post_llm_decision(
                in_row,
                MatchDecision(
                    account_code=bad_code,
                    account_name=bad_name,
                    source="llm",
                    confidence=0.6,
                    reason="wrong",
                ),
                chart,
            )
            is None
        )

    # 3) Ertesi gün (+1 gün) `giden işlemin iadesi` çifti reversal_pair olarak atlanır
    out_day1 = StatementRow(
        row_index=3,
        txn_date=date(2026, 8, 27),
        description="ALFA TICARET LTD. EFT",
        amount=Decimal("-4200.00"),
        direction="out",
        counterparty="ALFA TICARET LTD.",
    )
    in_day2 = StatementRow(
        row_index=4,
        txn_date=date(2026, 8, 28),
        description="ALFA TICARET LTD. tarafına giden işlemin iadesi",
        amount=Decimal("4200.00"),
        direction="in",
        counterparty="ALFA TICARET LTD.",
    )
    pending, skipped = _partition_reversal_pairs([out_day1, in_day2], "102.01.001")
    assert pending == []
    assert len(skipped) == 2
    assert {d.source for _, d in skipped} == {"reversal_pair"}


def test_chart_counterpart_strips_noise_expands_abbr_and_matches_truncated_tail() -> None:
    """`T.C.`, e-Fatura no, kısaltma genişletme ve kesilmiş son kelime önek eşleşmesi."""
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="120.01.0001",
                name="ORNEK ENERJİ İNŞAAT SAN. VE TİC. LTD. ŞTİ.",
                currency="TRY",
            ),
            AccountInfo(
                code="120.01.0002",
                name="SINIRLI SORUMLU ANADOLU MOTORLU TAŞIYICILAR KOOPERATİFİ",
                currency="TRY",
            ),
        ]
    )

    dec1 = chart.match_counterpart(
        "34 ABC 123 DEMİR NAKLİYE BEDELİ "
        "( Türkiye Cumhuriyeti ORNEK ENERJİ İNŞ. SAN. VE TİC. LTD. ŞTİ - G",
        direction="in",
    )
    assert dec1 is not None
    assert dec1.account_code == "120.01.0001"
    assert dec1.source == "chart"

    dec2 = chart.match_counterpart(
        "INV2026000000137NOLU FT BED ÖDEMESİ SINIRLI SORUMLU ANADOLU MOTORLU TA",
        direction="in",
        own_company_name="ORNEK HOLDING A.S.",
    )
    assert dec2 is not None
    assert dec2.account_code == "120.01.0002"
    assert dec2.source == "chart"


def test_ambiguous_virman_rule_returns_none_instead_of_lazy_fallback() -> None:
    """Karşı 102.* çözülemeyen `kurumsal_virman` kuralı tembel 999.99.999 mesajı üretmez."""
    from bank2luca.rules_engine import RulesEngine

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Banka A TRY", currency="TRY"),
            AccountInfo(code="102.02.001", name="Banka B TRY", currency="TRY"),
        ]
    )
    engine = RulesEngine.from_workspace()
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 29),
        description="Hesaplar arası virman",
        amount=Decimal("-5000.00"),
        direction="out",
        currency="TRY",
    )
    assert engine.match(row, chart=chart) is None

    # chart.match_counterpart() tek başına çağrıldığında da "cari hesaba mahsuben" soyulmalı
    cari_chart = ChartOfAccounts(
        [AccountInfo(code="320.01.001", name="DELTA DEMIR LTD. STI.", currency="TRY")]
    )
    dec = cari_chart.match_counterpart(
        "CARİ HESABA MAHSUBEN DELTA DEMİR LTD. ŞTİ.",
        direction="out",
    )
    assert dec is not None
    assert dec.account_code == "320.01.001"
    assert dec.source == "chart"


def test_two_pass_cross_statement_virman_resolves_and_skips_duplicate(tmp_path: Path) -> None:
    """İki turlu çapraz indeks: 1. ekstre 102.02.0001 yazar, 2. ekstre mükerrer atlar."""
    from bank2luca.pipeline import build_cross_statement_index, parse_statement_file

    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.0001", name="Banka A TRY", currency="TRY"),
            AccountInfo(code="102.02.0001", name="Banka B TRY", currency="TRY"),
        ]
    )
    chart.save_cache(ws.accounts_cache_path)

    s1 = tmp_path / "banka_a.csv"
    s1.write_text(
        "Tarih;Açıklama;Evrak No;Tutar\n15.08.2026;ORNEK TRANSFER;EVR-77;-25.000,00\n",
        encoding="utf-8-sig",
    )
    s2 = tmp_path / "banka_b.csv"
    s2.write_text(
        "Tarih;Açıklama;Evrak No;Tutar\n15.08.2026;ORNEK TRANSFER;EVR-77;25.000,00\n",
        encoding="utf-8-sig",
    )
    prof = load_profile("signed_amount", workspace=ws)
    cross_idx = build_cross_statement_index(
        [
            ("102.01.0001", parse_statement_file(s1, prof), s1.name),
            ("102.02.0001", parse_statement_file(s2, prof), s2.name),
        ]
    )
    registry = IntraCompanyTransferRegistry()

    r1 = run_statement_pipeline(
        statement_path=s1,
        profile=prof,
        workspace=ws,
        bank_account_code="102.01.0001",
        virman_registry=registry,
        cross_statement_index=cross_idx,
    )
    r2 = run_statement_pipeline(
        statement_path=s2,
        profile=prof,
        workspace=ws,
        bank_account_code="102.02.0001",
        virman_registry=registry,
        cross_statement_index=cross_idx,
    )

    assert r1.voucher_line_count == 2
    assert r1.skipped_virman_count == 0
    wb1 = load_workbook(r1.luca_output_path)
    ws1 = wb1[wb1.sheetnames[0]]
    codes1 = {ws1.cell(row=2, column=4).value, ws1.cell(row=3, column=4).value}
    assert codes1 == {"102.01.0001", "102.02.0001"}

    assert r2.voucher_line_count == 0
    assert r2.skipped_virman_count == 1
    rwb2 = load_workbook(r2.review_report_path)
    rws2 = rwb2["Inceleme_Raporu"]
    note = str(rws2.cell(row=2, column=13).value)
    assert "Mükerrer şirket içi virman atlandı" in note
    assert "banka_a.csv / 102.01.0001" in note


def test_generic_fx_and_virman_suffix_chain_a_b_c() -> None:
    """Sentetik hesap/sonek/tutar*kur ile banka-bağımsız (a), (b), (c) çözümleme zinciri."""
    from bank2luca.normalization import extract_account_ref_suffixes
    from bank2luca.pipeline import build_cross_statement_index
    from bank2luca.rules_engine import match_generic_accounting_rule

    # 1) Jenerik sonek çıkarıcı (tireli şube-hesap, uzun hesap no, maskeli son hane)
    s1 = extract_account_ref_suffixes("1234-9876543")
    assert "543" in s1 and "6543" in s1 and "876543" in s1
    s2 = extract_account_ref_suffixes("9999888877776666")
    assert "6666" in s2 and "776666" in s2
    assert "567" in extract_account_ref_suffixes("TR00*567")

    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.10.0001",
                name="Demo Banka TRY 567",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.10.0002",
                name="Demo Banka TRY 6666",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.10.0003",
                name="Demo Banka USD 1111",
                currency="USD",
                currency_explicit=True,
            ),
        ]
    )

    # (a) cross_statement_index: USD * kur ~= TRY karşı bacak (<= 0.05 TL)
    fx_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 20),
        description="DÖVİZ SATIŞI 100 USD",
        amount=Decimal("-100.00"),
        direction="out",
        currency="USD",
        exchange_rate=Decimal("40.1234"),
    )
    try_leg = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 20),
        description="Döviz satış TL karşılığı",
        amount=Decimal("4012.34"),
        direction="in",
        currency="TRY",
    )
    cross_idx = build_cross_statement_index([("102.10.0002", [try_leg], "demo_try.csv")])
    hit_a = cross_idx.find_counter_leg("102.10.0003", fx_row)
    assert hit_a is not None and hit_a.bank_code == "102.10.0002"
    dec_a = match_generic_accounting_rule(
        fx_row,
        chart,
        bank_account_code="102.10.0003",
        opposite_102_code=hit_a.bank_code,
    )
    assert dec_a is not None and dec_a.account_code == "102.10.0002"

    # (b) Hesap no / sonek eşleşmesi (9999888877776666 -> 102.10.0002, TR00*567 -> 102.10.0001)
    fx_long = StatementRow(
        row_index=3,
        txn_date=date(2026, 8, 21),
        description="DÖVİZ SATIŞI 9999888877776666 nolu hesaba",
        amount=Decimal("-50.00"),
        direction="out",
        currency="USD",
    )
    dec_b1 = match_generic_accounting_rule(fx_long, chart, bank_account_code="102.10.0003")
    assert dec_b1 is not None and dec_b1.account_code == "102.10.0002"

    fx_mask = StatementRow(
        row_index=4,
        txn_date=date(2026, 8, 21),
        description="DÖVİZ SATIŞI TR00*567",
        amount=Decimal("-50.00"),
        direction="out",
        currency="USD",
    )
    dec_b2 = match_generic_accounting_rule(fx_mask, chart, bank_account_code="102.10.0003")
    assert dec_b2 is not None and dec_b2.account_code == "102.10.0001"

    # (c) Aynı bankada yalnızca 1 adet açık karşı-döviz 102.* varsa onu seçer
    single_pair_chart = ChartOfAccounts(
        [
            AccountInfo(
                code="102.20.0001",
                name="Freedom Bank TRY",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="102.20.0002",
                name="Freedom Bank USD",
                currency="USD",
                currency_explicit=True,
            ),
        ]
    )
    fx_plain = StatementRow(
        row_index=5,
        txn_date=date(2026, 8, 22),
        description="DÖVİZ SATIŞI",
        amount=Decimal("-200.00"),
        direction="out",
        currency="USD",
    )
    dec_c = match_generic_accounting_rule(
        fx_plain,
        single_pair_chart,
        bank_account_code="102.20.0002",
    )
    assert dec_c is not None and dec_c.account_code == "102.20.0001"


def test_leading_ucret_try_uz_fee_and_generic_trade_stop_words() -> None:
    """`ÜCRET` öneki/`TRY ÜZ` -> 770.* (180.* reddi) ve `İTH`/`İHR`/`İÇ`/`DIŞ` cari filtresi."""
    from bank2luca.pipeline import _validate_post_llm_decision
    from bank2luca.rules_engine import match_generic_accounting_rule

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Demo Banka TRY"),
            AccountInfo(code="180.01.001", name="Gelecek Aylara Ait Giderler"),
            AccountInfo(code="770.01.001", name="Brüt Ücretler"),
            AccountInfo(code="770.02.005", name="Banka Masraf ve Komisyon"),
            AccountInfo(code="320.01.001", name="BETA İTH. İHR. İÇ DIŞ SAN. TİC. LTD. ŞTİ."),
        ]
    )

    for desc in ("ÜCRET 150,00 EFT İŞLEMİ", "TRY ÜZ KESİNTİ 25,00"):
        row = StatementRow(
            row_index=1,
            txn_date=date(2026, 8, 25),
            description=desc,
            amount=Decimal("-25.00"),
            direction="out",
        )
        dec = match_generic_accounting_rule(row, chart)
        assert dec is not None
        assert dec.account_code == "770.02.005"
        assert dec.source == "rule"

        bad_180 = MatchDecision(
            account_code="180.01.001",
            account_name="Gelecek Aylara Ait Giderler",
            source="llm",
            confidence=0.8,
            reason="wrong",
        )
        assert _validate_post_llm_decision(row, bad_180, chart) is None

    # Yalnızca İTH / İHR / İÇ / DIŞ / SAN / TİC / LTD / ŞTİ ortak -> post-LLM reddi
    cari_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 25),
        description="ALFA İTH. İHR. İÇ DIŞ SAN. TİC. LTD. ŞTİ. ödeme",
        amount=Decimal("-1000.00"),
        direction="out",
    )
    bad_cari = MatchDecision(
        account_code="320.01.001",
        account_name="BETA İTH. İHR. İÇ DIŞ SAN. TİC. LTD. ŞTİ.",
        source="llm",
        confidence=0.75,
        reason="genel kisaltmalar benziyor",
    )
    assert _validate_post_llm_decision(cari_row, bad_cari, chart) is None


def test_loan_installment_penalty_and_short_tcmb_bank_code() -> None:
    """`Müşteri-EkNo`+`Taksit No`, gecikme cezası ve 1-3 haneli `Bank.Kodu= XX` eşleşmesi."""
    from bank2luca.pipeline import _validate_post_llm_decision
    from bank2luca.rules_engine import (
        extract_tcmb_bank_token,
        match_generic_accounting_rule,
        match_self_company_virman,
    )

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Freedom Bank TRY"),
            AccountInfo(code="102.02.001", name="VakıfBank TRY"),
            AccountInfo(code="300.01.001", name="Freedom Bank Kredi"),
            AccountInfo(code="120.01.001", name="Alıcı Cari"),
            AccountInfo(code="780.01.001", name="Gecikme Cezası ve Finansman Gideri"),
        ]
    )

    # 1) Müşteri-EkNo + Taksit No -> 300.* (asla 120.* değil)
    inst_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 27),
        description="Müşteri-EkNo: 123456-2 Taksit No: 5 Ödeme",
        amount=Decimal("-18000.00"),
        direction="out",
    )
    inst_dec = match_generic_accounting_rule(inst_row, chart, bank_account_code="102.01.001")
    assert inst_dec is not None and inst_dec.account_code == "300.01.001"
    bad_120 = MatchDecision(
        account_code="120.01.001",
        account_name="Alıcı Cari",
        source="llm",
        confidence=0.8,
        reason="wrong",
    )
    assert _validate_post_llm_decision(inst_row, bad_120, chart) is None

    # 2) GECİKME CEZASI + TAKSİT -> 780.* (asla 120.* / 320.* değil)
    pen_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 27),
        description="TAKSİT GECİKME CEZASI",
        amount=Decimal("-450.00"),
        direction="out",
    )
    pen_dec = match_generic_accounting_rule(pen_row, chart, bank_account_code="102.01.001")
    assert pen_dec is not None and pen_dec.account_code == "780.01.001"
    assert _validate_post_llm_decision(pen_row, bad_120, chart) is None

    # 3) Gönd.Bank.Kodu= 15 / Bank.Kodu= 15 -> zfill(4) -> 0015 (VakıfBank 102.02.001)
    assert extract_tcmb_bank_token("Bank.Kodu= 15") == "vakifbank"
    assert extract_tcmb_bank_token("Gönd.Bank.Kodu= 15") == "vakifbank"
    virman_row = StatementRow(
        row_index=3,
        txn_date=date(2026, 8, 27),
        description="ORNEK HOLDING DEMIR A.S. virman Bank.Kodu= 15",
        amount=Decimal("10000.00"),
        direction="in",
    )
    vdec = match_self_company_virman(
        virman_row,
        chart,
        own_company_name="ORNEK HOLDING DEMIR A.S.",
        bank_account_code="102.01.001",
    )
    assert vdec is not None and vdec.account_code == "102.02.001"
