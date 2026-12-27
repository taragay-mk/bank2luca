"""luca-bank-csv paritesi: SQL/e-Defter güvenliği, gürültü temizliği, FX kesme ve şablonlar."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from bank2luca.luca_writer import build_voucher_lines
from bank2luca.models import MatchDecision, StatementRow
from bank2luca.sanitizer import (
    format_standardized_description,
    normalize_matching_key,
    remove_noise,
    sanitize_description,
)
from bank2luca.text_safety import (
    MAX_DESCRIPTION_LENGTH,
    clean_doc_no,
    is_edefter_safe,
    sanitize_text,
    strip_edge_punct,
    tr_lower,
    tr_upper,
    truncate_with_fx,
)


def test_sql_edefter_control_chars_and_symbols_sanitized() -> None:
    raw = "A&B\u200b LTD.\u00ad <test> {1} [2] ~`^| 'x' \"y\" \\ ; % 100₺ 50€\ufeff\x07…"
    cleaned = sanitize_text(raw)
    assert is_edefter_safe(cleaned) is True
    assert "A ve B" in cleaned
    assert "100TL" in cleaned
    assert "50EUR" in cleaned
    for bad in ("'", '"', "\\", ";", "%", "<", ">", "&", "{", "}", "[", "]", "~", "`", "^", "|"):
        assert bad not in cleaned
    assert "\u200b" not in cleaned
    assert "\u00ad" not in cleaned
    assert "\ufeff" not in cleaned
    assert "\x07" not in cleaned


def test_turkish_case_and_clean_doc_no() -> None:
    assert tr_lower("İSTANBUL IĞDIR") == "istanbul ığdır"
    assert tr_upper("istanbul ığdır") == "İSTANBUL IĞDIR"

    assert clean_doc_no(12345.0) == "12345"
    assert clean_doc_no("1.23E+10") == "12300000000"
    assert clean_doc_no("A&B'12;34%\\") == "AB1234"
    assert clean_doc_no(float("nan")) == ""


def test_remove_noise_strips_labeled_tax_branch_query_and_iban() -> None:
    raw = (
        "ORNEK TEKNOLOJI A.Ş. Merkez Şubesi - V.D.: Örnek Vergi - "
        "V.N.: 1234567890 - Sorgu No: ABC-999 - Ref No: 887766 - "
        "Fiş No: 4455 - Müşteri No: 112233 - Şube: Anadolu () "
        "TR12 3456 7890 1234 5678 9012 34"
    )
    cleaned = remove_noise(raw)
    assert "ORNEK TEKNOLOJI" in cleaned
    assert "A.Ş." not in cleaned
    for noise in (
        "V.D.",
        "V.N.",
        "1234567890",
        "ABC-999",
        "887766",
        "4455",
        "112233",
        "Anadolu",
        "Merkez Şubesi",
        "()",
        "TR12",
    ):
        assert noise not in cleaned


def test_strip_edge_punct_preserves_abbreviation_dots_and_word_boundary_fx() -> None:
    assert strip_edge_punct(" - ORNEK A.Ş. , ") == "ORNEK A.Ş."
    assert strip_edge_punct("ORNEK LTD. ŞTİ.") == "ORNEK LTD. ŞTİ."
    assert strip_edge_punct("ORNEK YETK.") == "ORNEK YETK."
    assert strip_edge_punct("ORNEK FIRMA...") == "ORNEK FIRMA"

    long_desc = (
        "ORNEK TEKNOLOJI ANONIM SIRKETI uzun bir aciklama metni olarak yazilmistir "
        "ve bu kisim siniri asacak kadar uzundur Döviz Satış Kur: 49,8219"
    )
    result = truncate_with_fx(long_desc, max_len=MAX_DESCRIPTION_LENGTH)
    assert len(result) <= MAX_DESCRIPTION_LENGTH
    assert result.endswith("Döviz Satış Kur: 49,8219")
    assert result.count("49,8219") == 1

    # Sözcük ortasından kesmemeli
    sample = "ALFA BETA GAMMA DELTA EPSILON ZETA ETA THETA IOTA KAPPA LAMBDA MU NU"
    cut = truncate_with_fx(sample, max_len=30)
    assert len(cut) <= 30
    assert cut.split()[-1] in sample.split()

    # sanitize_description evrensel temizlikte hukuki eki temizler
    assert sanitize_description("ORNEK ANONİM ŞİRKETİ") == "ORNEK"


def test_universal_cleaner_preserves_fx_amounts_and_handles_all_bank_noise() -> None:
    # 1) İşbank kur (49,8219000) korunur; 6126-xxxxxxx ve İŞCEP temizlenir
    cleaned_fx = remove_noise("6126-0338173.İŞCEP. DÖVİZ SATIŞ / 49,8219000")
    assert "49,8219000" in cleaned_fx
    assert "6126-0338173" not in cleaned_fx
    assert "İŞCEP" not in cleaned_fx
    # 2) Tutar + TRY ÜZ. ve H26... referansı temizlenir, ÜCRET/BSMV korunur
    assert remove_noise("ÜCRET H2611389526242 125000,00 TRY ÜZ.") == "ÜCRET"
    assert remove_noise("BSMV H2610285320081 7,98 TRY ÜZ.") == "BSMV"
    # 3) İşbank * ayırıcı
    assert "*" not in remove_noise("INV2026-100*ORNEK AGRO*H2610283174918")
    # 4) VakıfBank sorgu numaralı ve QNB boş VADE TARİHİ:
    assert "sorgu numaralı" not in remove_noise("9875657 sorgu numaralı ORNEK")
    assert "VADE TARİHİ" not in remove_noise("VADELİ TEMDİT | VADE TARİHİ: 13.04.2026 |")
    # 5) Katılım PDF etiketleri ve maskeli yıldızlar
    cleaned_pdf = remove_noise("Amr= ORNEK Gönd.Bank.Kodu= 15 Müşteri-EkNo:982575-2000 ***********")
    for noise in ("Amr=", "Gönd.Bank.Kodu", "Müşteri-EkNo", "****"):
        assert noise not in cleaned_pdf


def test_concise_luca_display_cleaning_and_kept_context() -> None:
    # Şube-hesap, İŞCEP ve kanal artığı SATIŞ silinir; kur korunur
    assert (
        format_standardized_description("6126-0091614.İŞCEP. DÖVİZ SATIŞ / 49,8219000")
        == "DÖVİZ SATIŞ / 49,8219000"
    )
    assert format_standardized_description("6126-0338173.İŞCEP. SATIŞ ORNEK") == "ORNEK"
    # Döviz / POS / Satış iadesi bağlamında SATIŞ korunur
    assert "POS SATIŞ" in format_standardized_description("POS SATIŞ ORNEK")
    assert "SATIŞ İADESİ" in format_standardized_description("ORNEK SATIŞ İADESİ")

    # Ek kur biçimleri (boşluklu KUR ve 1 USD = ...) kısaltma sırasında korunur
    long_kur = "ORNEK FIRMA " + ("uzun aciklama kelimesi " * 5) + "KUR 49,8219"
    res_kur = format_standardized_description(long_kur)
    assert len(res_kur) <= MAX_DESCRIPTION_LENGTH
    assert res_kur.endswith("KUR 49,8219")

    long_pair = "ORNEK FIRMA " + ("uzun aciklama kelimesi " * 5) + "1 USD = 49,8219"
    res_pair = format_standardized_description(long_pair)
    assert len(res_pair) <= MAX_DESCRIPTION_LENGTH
    assert res_pair.endswith("1 USD = 49,8219")

    # NOLU FATURA ÖDEMESİ -> F.X ve tarafından aktarılan temizliği
    assert (
        format_standardized_description("ORNEK SANAYİ TİCARET A.Ş. 139 NOLU FATURA ÖDEMESİ FAST")
        == "ORNEK F.139"
    )
    assert (
        format_standardized_description("ORNEK LTD. ŞTİ. tarafından aktarılan su kirası")
        == "ORNEK su kirası"
    )
    assert format_standardized_description("AHMET DENEME SMMM") == "AHMET DENEME SMMM"
    assert format_standardized_description("ORNEK A.Ş. sehven iade") == "ORNEK sehven iade"

    # ÜCRET ve BSMV işlem türü korunur (bank_fee kuralıyla bile)
    assert (
        format_standardized_description(
            "ÜCRET H2611389526242 125000,00 TRY ÜZ.",
            rule_id="bank_fee",
        )
        == "ÜCRET"
    )
    assert (
        format_standardized_description(
            "BSMV H2610285320081 7,98 TRY ÜZ.",
            rule_id="bank_fee",
        )
        == "BSMV"
    )

    # VDKOD, KURUM KOD ve bağlamlı GİB temizlenir; haciz/icra kısa dosya no korunur
    assert (
        format_standardized_description("GİB VDKOD:031250 KURUM KOD:9981 e-haciz bloke ..4415")
        == "e-haciz bloke ..4415"
    )
    assert (
        format_standardized_description("GİB e-haciz bloke iptal 2026/6343")
        == "e-haciz bloke iptal 2026/6343"
    )
    assert format_standardized_description("..4415 e-haciz bloke") == "..4415 e-haciz bloke"
    # Başka vergi/haciz bağlamı yoksa GİB korunur
    assert format_standardized_description("GİB 2026/6343") == "GİB 2026/6343"


def test_normalize_matching_key_ignores_labeled_noise() -> None:
    k1 = normalize_matching_key(
        "ORNEK LTD. ŞTİ. - V.D.: Birinci - V.N.: 1111111111 - Sorgu No: 12345"
    )
    k2 = normalize_matching_key(
        "ORNEK LTD. ŞTİ. - V.D.: Ikinci - V.N.: 2222222222 - Sorgu No: 99999"
    )
    assert k1 == k2


def test_standardized_luca_templates_and_pos_commission_cap() -> None:
    assert (
        format_standardized_description(
            "12345678 hesabına para isteme virman Döviz Satış Kur: 49,8219",
            direction="out",
            rule_id="fx_exchange",
        )
        == "Virman Döviz Satış Kur: 49,8219"
    )

    assert (
        format_standardized_description(
            "2026 KASIM MAAŞ ÖDEMESİ",
            counterparty="MEHMET ORNEK",
            direction="out",
        )
        == "MEHMET ORNEK - 2026 KASIM MAAŞ"
    )

    assert (
        format_standardized_description(
            "SWIFT GELEN IHRACAT BEDELI",
            counterparty="GLOBAL DEMO GMBH",
            direction="in",
        )
        == "GLOBAL DEMO GMBH - Swift"
    )

    assert (
        format_standardized_description(
            "ALFA LTD. ŞTİ. HAVALE",
            sanitized_description="ALFA",
            counterparty="ALFA LTD. ŞTİ.",
            direction="in",
        )
        == "ALFA"
    )

    long_pos = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 15),
        description=("AKPOS BATCH YATAN " + "COK UZUN POS ACIKLAMA METNI " * 4 + "KS:12.50TL"),
        amount=Decimal("1000.00"),
        direction="in",
        reference="1.23E+08",
        commission_amount=Decimal("12.50"),
        commission_account_code="770.02.001",
    )
    lines = build_voucher_lines(
        [(long_pos, MatchDecision("108.01.001", "POS", "rule", 0.9, "ok", rule_id="akpos_pos_ks"))],
        bank_account_code="102.01.001",
    )
    assert len(lines) == 3
    assert lines[0].document_no == "123000000"
    for line in lines:
        assert len(line.line_description) <= MAX_DESCRIPTION_LENGTH
        assert is_edefter_safe(line.line_description)
    assert lines[1].line_description.endswith("(POS Komisyon)")
