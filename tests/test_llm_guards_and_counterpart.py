"""Post-LLM güvenlik korumaları, cari isim eşleştirme ve masraf testleri (sentetik)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from bank2luca.chart import ChartOfAccounts
from bank2luca.llm_guards import validate_post_llm_decision
from bank2luca.models import AccountInfo, MatchDecision, StatementRow
from bank2luca.pipeline import _partition_reversal_pairs, _validate_post_llm_decision
from bank2luca.rules_engine import match_generic_accounting_rule, match_self_company_virman


def test_vakifbank_strict_name_match_group_ban_fee_reversal_tax_and_dashed_tcmb(
    tmp_path: Path,
) -> None:
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.06", name="VakıfBank Grup Hesabı", currency="TRY"),
            AccountInfo(code="102.06.0002", name="VakıfBank Vadesiz TL", currency="TRY"),
            AccountInfo(code="102.07.0001", name="Vakıf Katılım TL", currency="TRY"),
            AccountInfo(code="120.01.001", name="Ali Aydoğan", currency="TRY"),
            AccountInfo(code="120.01.002", name="MEHMET ÖZTÜRK", currency="TRY"),
            AccountInfo(code="120.01.003", name="Bayram Deneme", currency="TRY"),
            AccountInfo(code="190.01.001", name="Devreden KDV", currency="TRY"),
            AccountInfo(code="770.02.005", name="Banka Masraf ve Komisyon", currency="TRY"),
        ]
    )

    # 1) Sadece ilk ad veya sadece soyad eşleşmesi post-LLM'de kesin reddedilir
    bad_pairs = [
        ("ALİ KARA ödeme", "120.01.001", "Ali Aydoğan"),
        ("MEHMET HANÇER ödeme", "120.01.002", "MEHMET ÖZTÜRK"),
        ("MESUT ORNEKSOY ödeme", "120.01.003", "Bayram Deneme"),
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
        description="Örnek Vergi Dairesi Ödemesi",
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
        description="MUSTAFA ORNEKSOY gelen transfer",
        amount=Decimal("2500.00"),
        direction="in",
        counterparty="MUSTAFA ORNEKSOY",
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


def test_leading_ucret_try_uz_fee_and_generic_trade_stop_words() -> None:
    """`ÜCRET` öneki/`TRY ÜZ` -> 770.* (180.* reddi) ve `İTH`/`İHR`/`İÇ`/`DIŞ` cari filtresi."""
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


def test_abbreviated_long_registry_name_matches_320_over_159_and_ranks_first() -> None:
    """`İBAN MERKEZ NEZDİNDEKİ ... NAK.İNŞ.TURZ.` uzun unvanlı `320.*` hesabını bulur."""
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="159.01.0001",
                name=(
                    "ORNEKMAVI PETROL NAKLİYE İNŞAAT TURİZM GIDA DEMİR ÇELİK "
                    "SANAYİ VE TİCARET LİMİTED ŞİRKETİ"
                ),
            ),
            AccountInfo(
                code="320.01.0001",
                name=(
                    "ORNEKMAVI PETROL NAKLİYE İNŞAAT TURİZM GIDA DEMİR ÇELİK "
                    "SANAYİ VE TİCARET LİMİTED ŞİRKETİ"
                ),
            ),
            AccountInfo(
                code="320.02.0001",
                name="BASKA PETROL NAKLİYAT İNŞAAT TURİZM SAN. VE TİC. LTD. ŞTİ.",
            ),
        ]
    )
    desc = "İBAN MERKEZ NEZDİNDEKİ ORNEKMAVI PETROL NAK.İNŞ.TURZ.TİC LTD ŞTİ - Giden TRANSFER"
    dec = chart.match_counterpart(desc, direction="out")
    assert dec is not None
    assert dec.account_code == "320.01.0001"
    assert dec.source == "chart"

    # search() de her iki doğru hesabı en üst sıraya getirmeli
    top = chart.search(desc, limit=3)
    assert {a.code for a in top[:2]} == {"159.01.0001", "320.01.0001"}


def test_contiguous_own_company_strip_try_currency_tiebreak_and_mid_truncation() -> None:
    """Bitişik kendi unvan soyma, TRY/USD kardeş ayrımı ve satır içi kesik kelime testi."""
    own = "ORNEK ANA LOJİSTİK A.Ş."
    chart = ChartOfAccounts(
        [
            AccountInfo(
                code="120.01.0001",
                name="KUZEY NAKLİYAT LOJİSTİK SAN. VE TİC. LTD. ŞTİ.",
            ),
            AccountInfo(
                code="120.02.0001",
                name="ORNEK YAN LOJİSTİK ANONİM ŞİRKETİ",
            ),
            AccountInfo(
                code="320.02.0001",
                name="ORNEK YAN LOJİSTİK ANONİM ŞİRKETİ",
            ),
            AccountInfo(
                code="120.03.0001.TRY",
                name="DEMO AGRO TRY",
                currency="TRY",
                currency_explicit=True,
            ),
            AccountInfo(
                code="120.03.0001.USD",
                name="DEMO AGRO USD",
                currency="USD",
                currency_explicit=True,
            ),
            AccountInfo(
                code="120.04.0001",
                name="CAN ORNEK NAKLİYAT OTOMOTİV İNŞAAT TURİZM GIDA SAN. VE TİC. LTD. ŞTİ.",
            ),
        ]
    )

    # 1) Kendi unvanındaki "LOJİSTİK" başka cariden silinmemeli
    dec1 = chart.match_counterpart(
        "2026000170 nakliye faturası bedeli KUZEY NAKLİYAT LOJİSTİK",
        direction="out",
        own_company_name=own,
    )
    assert dec1 is not None and dec1.account_code == "120.01.0001"

    # 2) Kendi unvanındaki "ORNEK" ve "LOJİSTİK" grup/kardeş şirketten silinmemeli
    dec2 = chart.match_counterpart(
        "ORNEK YAN LOJİSTİK A.Ş. - Gelen havale",
        direction="in",
        own_company_name=own,
    )
    assert dec2 is not None and dec2.account_code == "120.02.0001"

    # 3) TRY hareket .TRY kardeş hesabını .USD üzerinde seçmeli
    dec_try = chart.match_counterpart(
        "INV2026-100 FATURALAR DEMO AGRO TARIM GIDA",
        direction="in",
        preferred_currency="TRY",
        own_company_name=own,
    )
    assert dec_try is not None and dec_try.account_code == "120.03.0001.TRY"

    # 4) Satır içi kesik kelime ("OTOMOTİ" -> "OTOMOTİV") ve kısa 1. kelime + 2. kelime eşleşmesi
    dec_trunc = chart.match_counterpart(
        "CAN ORNEK NAKLİYAT OTOMOTİ INV2026000176 ft. ödemesi ( Türkiye Cumhuriyeti CAN ORNEK",
        direction="in",
        own_company_name=own,
    )
    assert dec_trunc is not None and dec_trunc.account_code == "120.04.0001"


def test_post_llm_rejects_self_bank_account_code() -> None:
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.0001", name="Örnek Banka Vadesiz TL", currency="TRY"),
            AccountInfo(code="102.01.0002", name="Örnek Banka Vadesiz USD", currency="USD"),
        ]
    )
    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 9, 10),
        amount=Decimal("2500.00"),
        direction="in",
        currency="TRY",
        description="Gelen havale transferi",
    )
    self_decision = MatchDecision(
        account_code=" 102.01.0001 ",
        account_name="Örnek Banka Vadesiz TL",
        source="llm",
        confidence=0.95,
        reason="Kendi hesabı",
    )
    assert (
        validate_post_llm_decision(
            row,
            self_decision,
            chart,
            bank_account_code="102.01.0001",
        )
        is None
    )


def test_partner_prefixes_and_professional_title_stop_words() -> None:
    chart = ChartOfAccounts(
        [
            AccountInfo(code="331.01.0001", name="Ornek Ortak Demir", currency="TRY"),
            AccountInfo(code="159.01.0001", name="Av.Ali Yılmaz", currency="TRY"),
            AccountInfo(code="131.01.0001", name="Selin Kaya", currency="TRY"),
            AccountInfo(code="431.01.0001", name="Burak Deniz", currency="TRY"),
            AccountInfo(code="320.01.0001", name="SMMM Ahmet Örnek", currency="TRY"),
        ]
    )

    partner_331 = chart.match_counterpart(
        "ORNEK ORTAK DEMİR borç ödemesi",
        direction="out",
    )
    assert partner_331 is not None and partner_331.account_code == "331.01.0001"

    lawyer_159 = chart.match_counterpart(
        "Ali Yılmaz vekalet avansı",
        direction="out",
    )
    assert lawyer_159 is not None and lawyer_159.account_code == "159.01.0001"

    partner_131 = chart.match_counterpart(
        "Selin Kaya havale",
        direction="out",
    )
    assert partner_131 is not None and partner_131.account_code == "131.01.0001"

    partner_431 = chart.match_counterpart(
        "Burak Deniz transfer",
        direction="in",
    )
    assert partner_431 is not None and partner_431.account_code == "431.01.0001"

    smmm_320 = chart.match_counterpart(
        "Ahmet Örnek müşavirlik bedeli",
        direction="out",
    )
    assert smmm_320 is not None and smmm_320.account_code == "320.01.0001"
