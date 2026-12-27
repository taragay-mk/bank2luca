"""Vadeli mevduat, kredi numarası/taksit/ceza ve maskeli kredi kartı testleri (sentetik)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from bank2luca.chart import ChartOfAccounts
from bank2luca.models import AccountInfo, MatchDecision, StatementRow
from bank2luca.pipeline import _validate_post_llm_decision
from bank2luca.rules_engine import (
    extract_tcmb_bank_token,
    match_generic_accounting_rule,
    match_self_company_virman,
)


def test_time_deposit_open_temdit_withholding_and_cross_bank_guard() -> None:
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


def test_loan_installment_penalty_and_short_tcmb_bank_code() -> None:
    """`Müşteri-EkNo`+`Taksit No`, gecikme cezası ve 1-3 haneli `Bank.Kodu= XX` eşleşmesi."""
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


def test_multi_leaf_193_matches_by_bank_and_multi_leaf_335_picks_salary() -> None:
    """Çoklu 193.* banka adıyla, çoklu 335.* alt tür/hafıza önceliğiyle çözülür."""
    from bank2luca.memory import MemoryStore
    from bank2luca.rules_engine import RulesEngine

    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.0001", name="Alternatifbank TRY", currency="TRY"),
            AccountInfo(code="102.02.0001", name="Anadolubank TRY", currency="TRY"),
            AccountInfo(code="193.01.0001", name="2026/1. Dönem Geçici Vergi Ödemesi"),
            AccountInfo(code="193.02.0001", name="Alternatifbank Stopaj Kesintisi"),
            AccountInfo(code="193.02.0002", name="Anadolubank Stopaj Kesintisi"),
            AccountInfo(code="642.01.0001", name="Alternatifbank Faiz Gelirleri"),
            AccountInfo(code="642.01.0002", name="Anadolubank Faiz Gelirleri"),
            AccountInfo(code="335.01.0001", name="Personel Ücret Ödemeleri"),
            AccountInfo(code="335.01.0002", name="Yönetim Huzur Hakkı Ödemesi"),
            AccountInfo(code="335.01.0003", name="Otomatik BES Kesintileri"),
            AccountInfo(code="335.01.0004", name="Personel İhbar Tazminatı Ödemesi"),
            AccountInfo(code="335.01.0005", name="Personel Ücret Ödemeleri"),
        ]
    )

    # 1a) 642.*: aktif 102 bankasına göre tekil faiz geliri eşleşmesi (review_required=False)
    faiz_row = StatementRow(
        row_index=0,
        txn_date=date(2026, 8, 31),
        description="VADELİ HESAP TEMDİT | FAİZ ORANI: 35.00",
        amount=Decimal("1500.00"),
        direction="in",
        currency="TRY",
    )
    dec_642 = match_generic_accounting_rule(
        faiz_row,
        chart,
        bank_account_code="102.02.0001",
    )
    assert dec_642 is not None
    assert dec_642.account_code == "642.01.0002"
    assert dec_642.review_required is False

    # 1b) 193.*: aktif 102 bankasına göre tekil stopaj eşleşmesi (review_required=False)
    stopaj_row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 31),
        description="VADELİ HESAP TEMDİT | FAİZ ORANI: 35.00",
        amount=Decimal("-250.00"),
        direction="out",
        currency="TRY",
    )
    dec_193 = match_generic_accounting_rule(
        stopaj_row,
        chart,
        bank_account_code="102.02.0001",
    )
    assert dec_193 is not None
    assert dec_193.account_code == "193.02.0002"
    assert dec_193.review_required is False

    # 2) 335.*: tekil ücret hesabı varken doğrudan seçilir (huzur/BES/ihbar hariç)
    single_salary_chart = ChartOfAccounts(
        [
            AccountInfo(code="335.01.0001", name="Personel Ücret Ödemeleri"),
            AccountInfo(code="335.01.0002", name="Yönetim Huzur Hakkı Ödemesi"),
            AccountInfo(code="335.01.0003", name="Otomatik BES Kesintileri"),
            AccountInfo(code="335.01.0004", name="Personel İhbar Tazminatı Ödemesi"),
        ]
    )
    engine = RulesEngine.from_workspace()
    salary_row = StatementRow(
        row_index=2,
        txn_date=date(2026, 8, 31),
        description="2026 AĞUSTOS MAAŞ ÖDEMESİ",
        amount=Decimal("-25000.00"),
        direction="out",
        currency="TRY",
    )
    dec_335 = engine.match(salary_row, chart=single_salary_chart)
    assert dec_335 is not None
    assert dec_335.account_code == "335.01.0001"
    assert dec_335.source == "rule"

    # 3) İki adet "Personel Ücret Ödemeleri" varsa hafızadaki sık kullanılanı tercih eder
    mem = MemoryStore()
    mem.learn("MEHMET ORNEK MAAS ODEMESI", "335.01.0005", direction="out")
    dec_335_tie = engine.match(salary_row, chart=chart, memory=mem)
    assert dec_335_tie is not None
    assert dec_335_tie.account_code == "335.01.0005"
    assert dec_335_tie.review_required is True
    assert "335.01.0001" in dec_335_tie.reason

    # 4) "SUBESI" kelimesi içindeki "bes" alt dizesi 335.01.0003 (BES) hesabını tetiklememeli
    subesi_salary = StatementRow(
        row_index=3,
        txn_date=date(2026, 5, 1),
        description="2026 NİSAN MAAŞ ÖDEMESİ - IBAN MERKEZ SUBESI NEZDİNDEKİ PERSONEL",
        amount=Decimal("-28000.00"),
        direction="out",
        currency="TRY",
    )
    dec_subesi = engine.match(subesi_salary, chart=single_salary_chart)
    assert dec_subesi is not None
    assert dec_subesi.account_code == "335.01.0001"
