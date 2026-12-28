"""Canlı denetim sonrası genel düzeltmelerin sentetik regresyon testleri."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from bank2luca.bank_registry import strip_intermediary_bank_names
from bank2luca.chart import ChartOfAccounts
from bank2luca.llm_guards import validate_post_llm_decision
from bank2luca.memory import MemoryStore
from bank2luca.models import AccountInfo, MatchDecision, StatementRow
from bank2luca.normalization import strip_counterpart_noise
from bank2luca.pipeline import _pick_chart_or_memory
from bank2luca.rules_engine import (
    RulesEngine,
    match_generic_accounting_rule,
    match_self_company_virman,
)
from bank2luca.sanitizer import extract_transfer_parties, normalize_matching_key


def test_turkish_bank_prefix_turkiye_cumhuriyeti_removed_case_insensitively() -> None:
    raw = "TÜRKİYE CUMHURİYETİ ZİRAAT BANKASI A.Ş. - ORNEK DENEME"
    stripped = strip_intermediary_bank_names(raw)
    assert "TÜRKİYE" not in stripped
    assert "CUMHURİYETİ" not in stripped
    assert "ORNEK DENEME" in stripped

    cleaned = strip_counterpart_noise("Türkiye Ahmet Deneme - Giden FAST")
    assert "Türkiye" not in cleaned
    assert "Ahmet Deneme" in cleaned


def test_tarafindan_transfer_extracts_counterparty_and_blocks_false_virman() -> None:
    own = "ORNEK HOLDING LOJISTIK A.S."
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.04.0001", name="Ziraat Vadesiz TL", currency="TRY"),
            AccountInfo(code="102.06.0001", name="Vakifbank Vadesiz TL", currency="TRY"),
        ]
    )
    raw = (
        "ABC2026000000001/TÜRKİYE CUMHURİYETİ ZİRAAT BANKASI A.Ş.-0010-90001-100001 "
        "sorgu numaralı ORNEK TAHMIL TAHLIYE SANAYI TICARET LIMITED tarafından "
        "ORNEK HOLDING LOJISTIK A.Ş. tarafına gelen EFT"
    )
    party, action = extract_transfer_parties(raw, own_company=own, direction="in")
    assert "ORNEK TAHMIL TAHLIYE" in party
    assert action == "Gelen EFT"

    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 9, 10),
        description=raw,
        amount=Decimal("50000.00"),
        direction="in",
        currency="TRY",
        counterparty=party,
    )
    assert (
        match_self_company_virman(row, chart, own_company_name=own, bank_account_code="102.06.0001")
        is None
    )


def test_cross_bank_iban_3digit_collision_and_masked_card_cannot_virman() -> None:
    own = "ORNEK HOLDING LOJISTIK A.S."
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.06.0001", name="Vakifbank TR11**1111 Vadesiz TL", currency="TRY"),
            AccountInfo(code="102.06.0096", name="Vakifbank TR35**2908 Vadeli TL", currency="TRY"),
        ]
    )
    # Halkbank (00012) IBAN sonu 2290 -> icinde '290' var ama Vakifbank TR35**2908 degil!
    row_person = StatementRow(
        row_index=1,
        txn_date=date(2026, 9, 12),
        description=(
            "ORNEK HOLDING LOJISTIK A.S. HESABINDAN "
            "TR000001200000000000002290 NO'LU DENEME KISI HESABINA EFT"
        ),
        amount=Decimal("-100000.00"),
        direction="out",
        currency="TRY",
        counterparty="DENEME KISI",
    )
    assert (
        match_self_company_virman(
            row_person, chart, own_company_name=own, bank_account_code="102.06.0001"
        )
        is None
    )

    # Maskeli kredi karti odemesi opposite_102_code gelse bile virman sayilmaz
    row_card = StatementRow(
        row_index=2,
        txn_date=date(2026, 4, 30),
        description="DİĞR 0000********1234 26/04/30 00 D.BED.",
        amount=Decimal("-500000.00"),
        direction="out",
        currency="TRY",
    )
    assert (
        match_self_company_virman(
            row_card,
            chart,
            own_company_name=own,
            bank_account_code="102.06.0001",
            opposite_102_code="102.06.0096",
        )
        is None
    )


def test_memory_lookup_blocks_mismatched_person_and_telecom_bill_key_clean() -> None:
    own = "ORNEK HOLDING LOJISTIK A.S."
    chart = ChartOfAccounts(
        [
            AccountInfo(code="320.01.0001", name="Hayali Kisi", currency="TRY"),
            AccountInfo(code="336.01.0001", name="Deneme Muhatap", currency="TRY"),
        ]
    )
    memory = MemoryStore()
    memory.learn(
        "ORNEK HOLDING LOJISTIK A.S. HESABINDAN HAYALI KISI",
        "320.01.0001",
        direction="out",
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 11, 25),
        description="ORNEK HOLDING LOJISTIK A.S. HESABINDAN DENEME MUHATAP",
        amount=Decimal("-87549.19"),
        direction="out",
        currency="TRY",
        counterparty="DENEME MUHATAP",
    )
    picked = _pick_chart_or_memory(row, memory, chart, set(), own_company_name=own)
    assert picked is None or picked.account_code != "320.01.0001"

    bill = (
        "1000000001 nolu OD**** ********* ******** ait 07.09.2026 Son Ödeme Tarihli "
        "2609071000000001 Fatura No'lu 21.772,10 tutarında ORNEKTELEKOM Fatura Tahsilatı"
    )
    key = normalize_matching_key(bill)
    assert "ornektelekom" in key
    assert "tutarinda" not in key


def test_icra_369_permit_770_insurance_not_sgk_and_340_llm_guard() -> None:
    chart = ChartOfAccounts(
        [
            AccountInfo(code="369.01.0001", name="Personel İcra Kesintileri", currency="TRY"),
            AccountInfo(code="360.01.0001", name="Ödenecek Vergiler", currency="TRY"),
            AccountInfo(code="361.01.0001", name="Ödenecek SGK Primleri", currency="TRY"),
            AccountInfo(code="770.02.0025", name="Ödenen Vergi Resim Harçlar", currency="TRY"),
            AccountInfo(code="340.01.0020", name="Ornek Holding Lojistik Ltd.Şti.", currency="TRY"),
        ]
    )
    row_icra = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 10),
        description="ORNEK PERSONEL 2026 İCRA ÖDEMESİ ORNEK VERGİ DAİRESİ MÜDÜRLÜĞÜ",
        amount=Decimal("-36000.00"),
        direction="out",
        currency="TRY",
    )
    dec_icra = match_generic_accounting_rule(row_icra, chart)
    assert dec_icra is not None and dec_icra.account_code == "369.01.0001"

    row_permit = StatementRow(
        row_index=2,
        txn_date=date(2026, 9, 18),
        description="Ulaştırma Bakanlığı Yetki Belgesi Tahsilatı",
        amount=Decimal("-7576.00"),
        direction="out",
        currency="TRY",
    )
    dec_permit = match_generic_accounting_rule(row_permit, chart)
    assert dec_permit is not None and dec_permit.account_code == "770.02.0025"

    # LLM'in alakasız 340.* cari önerisi reddedilmeli
    bad_llm = MatchDecision(
        account_code="340.01.0020",
        account_name="Ornek Holding Lojistik Ltd.Şti.",
        source="llm",
        confidence=0.80,
        reason="bad",
    )
    assert (
        validate_post_llm_decision(
            row_permit,
            bad_llm,
            chart,
            own_company_name="ORNEK HOLDING LOJISTIK A.S.",
        )
        is None
    )

    # Özel ferdi kaza sigortası SGK kuralını tetiklememeli
    engine = RulesEngine.from_workspace()
    row_ins = StatementRow(
        row_index=3,
        txn_date=date(2026, 7, 1),
        description="Ferdi Kaza Sigortası Poliçesinin İstihsal Prim Ödemesi. Yenileme No: 4",
        amount=Decimal("-350.00"),
        direction="out",
        currency="TRY",
    )
    ins_dec = engine.match(row_ins, chart=chart)
    assert ins_dec is None or ins_dec.rule_id != "sgk_odeme"

    row_sgk = StatementRow(
        row_index=4,
        txn_date=date(2026, 7, 1),
        description="SGK 4A Prim Ödemesi",
        amount=Decimal("-15000.00"),
        direction="out",
        currency="TRY",
    )
    sgk_dec = engine.match(row_sgk, chart=chart)
    assert sgk_dec is not None and sgk_dec.rule_id == "sgk_odeme"


def test_antrepo_not_repo_102_fx_no_cari_warning_corporate_card_and_utility_bill() -> None:
    from bank2luca.pipeline import _apply_fx_decision_rules

    chart = ChartOfAccounts(
        [
            AccountInfo(code="642.01.0001", name="Banka Faiz Gelirleri", currency="TRY"),
            AccountInfo(code="102.02.0001", name="Anadolubank TRY", currency="TRY"),
            AccountInfo(
                code="102.06.0002",
                name="Alternatifbank TRY",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(code="309.01.0006", name="Anadolubank Corporate ***0015", currency="TRY"),
            AccountInfo(
                code="320.1111111111", name="Ornektelekom Satis ve Dijital A.S.", currency="TRY"
            ),
            AccountInfo(
                code="320.2222222222", name="Ornektelekom Iletisim Hizmetleri A.S.", currency="TRY"
            ),
        ]
    )

    # 1) "antrepo" içinde "repo" geçtiği için 642.* faiz geliri kuralı tetiklenmez
    row_antrepo = StatementRow(
        row_index=1,
        txn_date=date(2026, 6, 11),
        description="antrepo kira / ORNEK GIDA",
        amount=Decimal("36500.00"),
        direction="in",
        currency="USD",
    )
    assert match_generic_accounting_rule(row_antrepo, chart) is None

    # Gerçek standalone repo faiz hala çalışır
    row_repo = StatementRow(
        row_index=2,
        txn_date=date(2026, 6, 11),
        description="gecelik repo getirisi",
        amount=Decimal("1200.00"),
        direction="in",
        currency="TRY",
    )
    repo_dec = match_generic_accounting_rule(row_repo, chart)
    assert repo_dec is not None and repo_dec.account_code == "642.01.0001"

    # 2) 102.* USD virman satırında "Dövizli cari alt hesap bulunamadı" uyarısı eklenmez
    row_fx_virman = StatementRow(
        row_index=3,
        txn_date=date(2026, 9, 14),
        description="Sirket ici virman",
        amount=Decimal("-10000.00"),
        direction="out",
        currency="USD",
        exchange_rate=Decimal("48.00"),
    )
    virman_dec = MatchDecision(
        account_code="102.06.0002",
        account_name="OtherBank TRY",
        source="rule",
        confidence=0.95,
        reason="Şirket içi virman (IBAN eşleşmesi)",
        rule_id="self_company_virman",
    )
    applied = _apply_fx_decision_rules(row_fx_virman, virman_dec, chart)
    assert applied.account_code == "102.06.0002"
    assert "Dövizli cari alt hesap bulunamadı" not in applied.reason

    # 3) Banka adı açıklamada olmasa bile bank_account_code üzerinden tekil 309.* Corporate bulunur
    row_card = StatementRow(
        row_index=4,
        txn_date=date(2026, 4, 30),
        description="DİĞR 0000********1234 26/04/30 00 D.BED.",
        amount=Decimal("-500000.00"),
        direction="out",
        currency="TRY",
    )
    card_dec = match_generic_accounting_rule(row_card, chart, bank_account_code="102.02.0001")
    assert card_dec is not None and card_dec.account_code == "309.01.0006"

    # 4) Fatura tahsilatında aynı markalı 2 cariden "İletişim" olan seçilir
    bill_dec = chart.match_counterpart(
        "ORNEKTELEKOM Fatura Tahsilatı",
        direction="out",
    )
    assert bill_dec is not None and bill_dec.account_code == "320.2222222222"
