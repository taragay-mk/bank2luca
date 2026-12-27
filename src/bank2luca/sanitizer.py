"""Banka açıklamalarını temizleme, karşı taraf çıkarımı, FX detay ve standart şablonlar."""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from bank2luca.bank_registry import strip_intermediary_bank_names
from bank2luca.normalization import (
    IBAN_RE,
    TOXIC_PHRASES_RE,
    extract_ibans,
    strip_counterpart_noise,
)
from bank2luca.tabular import fold_turkish, parse_turkish_decimal
from bank2luca.text_safety import (
    FX_RATE_CLAUSE_RE,
    MAX_DESCRIPTION_LENGTH,
    extract_fx_rate_clause,
    sanitize_text,
    strip_edge_punct,
    tr_lower,
    truncate_with_fx,
)

MULTI_SPACE_RE = re.compile(r"\s+")
FX_RATE_RE = FX_RATE_CLAUSE_RE
RATE_NUMBER_RE = re.compile(r"\d+(?:[.,]\d{1,8})?")

# Transfer ve iade kalıpları
VAKIF_TRANSFER_RE = re.compile(
    r"(?:tarihli\s+)?(?:sorgu\s+no['’]?lu\s+)?(.+?)\s+hesab[ıi]ndan\s+(.+?)\s+hesab[ıi]na\s+"
    r"(giden|gelen)?\s*(FAST|EFT|HAVALE)?",
    re.IGNORECASE,
)
IBAN_TRANSFER_RE = re.compile(
    r"TR\d{2}[\s\d\-]{20,30}\s+no['’]?lu\s+(.+?)\s+hesab[ıi]ndan\s+"
    r"TR\d{2}[\s\d\-]{20,30}\s+no['’]?lu\s+(.+?)\s+hesab[ıi]na",
    re.IGNORECASE,
)
REFUND_RE = re.compile(
    r"(?:sorgu\s+nolu\s+|sorgu\s+no['’]?lu\s+)?(.+?)\s+taraf[ıi]na\s+(?:hesab[ıi]na\s+)?"
    r"giden\s+i[şs]lemin\s+iadesi(?:\s*/\s*.*)?",
    re.IGNORECASE,
)
PARTICIPATION_AMIR_RE = re.compile(
    r"(?:amir|amr)\s*[:=]\s*([^,;|/]+?)(?=\s+(?:lehdar|lhd|al[ıi]c[ıi]|a[çc][ıi]klama|ref)\b|[,;|/]|$)",
    re.IGNORECASE,
)
PARTICIPATION_LEHDAR_RE = re.compile(
    r"(?:lehdar|lhd|al[ıi]c[ıi]|g[öo]nderen)\s*[:=]\s*([^,;|/]+?)"
    r"(?=\s+(?:amir|amr|a[çc][ıi]klama|ref|fast)\b|[,;|/]|$)",
    re.IGNORECASE,
)
FAST_GELEN_RE = re.compile(r"fast\s+gelen\s*[-:]\s*([^,;|/]+)", re.IGNORECASE)
LEAD_NOISE_RE = re.compile(
    r"^(?:\d{2}[./]\d{2}[./]\d{4}(?:\s+\d{2}:\d{2}(?::\d{2})?)?\s+"
    r"|\d{6,}\s+sorgu\s+no['’]?lu\s+|tarihli\s+|sorgu\s+no['’]?lu\s+|no['’]?lu\s+)+",
    re.IGNORECASE,
)
DATE_TIME_NOISE_RE = re.compile(
    r"\b\d{2}[./]\d{2}[./]\d{4}(?:\s+\d{2}:\d{2}(?::\d{2})?)?\b"
    r"|\b\d{2}:\d{2}(?::\d{2})?\b"
    r"|\b\d+\s*(?:sorgu|referans|ref)\s*no['’]?lu\b",
    re.IGNORECASE,
)
# Etiketli gürültü kalıpları (luca-bank-csv `remove_noise` paritesi)
_VN_RE = re.compile(
    r"(?:\.|\s|^)(?:V\.?N\.?|VKN|TCKN)\s*:?\s*\d{10,11}(?=\s|[.,\-)/]|$)",
    re.IGNORECASE,
)
_VD_RE = re.compile(
    r"(?:\.|\s|^)(?:V\.?D\.?)\s*:\s*[^.,;\-\r\n]+?"
    r"(?=\s*(?:\.?\s*(?:V\.?N\.?|VKN|Sorgu|Ref|TR\d)|[.,;\-]|$))",
    re.IGNORECASE,
)
_QUERY_NO_RE = re.compile(
    r"(?:Sorgu\s*(?:No|Numaras[ıi])?|Ref(?:erans)?\s*(?:No|Numaras[ıi])?|"
    r"Fi[şs]\s*No|M[üu][şs]teri\s*No)\s*:?\s*[A-Za-z0-9\-/]+",
    re.IGNORECASE,
)
_BRANCH_LABEL_RE = re.compile(
    r"(?:^|[\s,.\-])(?:[ŞşSs]ube(?:\s+Ad[ıi])?|[ŞşSs][Bb]\.?)\s*:\s*[^.,;\-\r\n]+?"
    r"(?=\s*(?:[.,;\-]|V\.?N\.?|V\.?D\.?|Sorgu|TR\d|$))",
    re.IGNORECASE,
)
_BRANCH_SUFFIX_RE = re.compile(
    r"(?<=\s)(?!A\.Ş\.|LTD\.|ŞTİ\.|TİCARET|SANAYİ|HOLDİNG|BANKASI)[A-ZÇĞİÖŞÜa-zçğıöşü0-9]+\s+"
    r"(?:[ŞşSs][Uu][Bb][Ee][Ss][İiIı]|[ŞşSs][Bb]\.)(?=\s|[.,\-)/]|$)"
)
_EMPTY_PARENS_RE = re.compile(r"\(\s*\)")
_ORPHAN_DASH_RE = re.compile(r"(?:\s*-\s*){2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:])")

_PERIOD_RE = re.compile(
    r"\b("
    r"(?:20\d{2}\s*[/-]?\s*(?:OCAK|ŞUBAT|MART|NİSAN|MAYIS|HAZİRAN|TEMMUZ|AĞUSTOS|EYLÜL|EKİM|KASIM|ARALIK"
    r"|SUBAT|NISAN|HAZIRAN|AGUSTOS|EYLUL|EKIM|0?[1-9]|1[0-2]))"
    r"|(?:(?:OCAK|ŞUBAT|MART|NİSAN|MAYIS|HAZİRAN|TEMMUZ|AĞUSTOS|EYLÜL|EKİM|KASIM|ARALIK"
    r"|SUBAT|NISAN|HAZIRAN|AGUSTOS|EYLUL|EKIM)\s*20\d{2})"
    r"|(?:(?:0?[1-9]|1[0-2])[./-]20\d{2})"
    r")\b",
    re.IGNORECASE,
)
_ACCOUNT_NO_RE = re.compile(r"\b(\d{8,26})\b")

_SALARY_KEYWORDS = (
    "maas",
    "ucret odemesi",
    "personel odemesi",
)
_REFUND_ESCROW_KEYWORDS = (
    "iade almak uzere",
    "emanet olarak gonderilen",
)
_SWIFT_KEYWORDS = ("swift", "ihracat bedeli", "ihracat bedel")
_VIRMAN_KEYWORDS = ("para isteme virman", "virman")
_POS_KEYWORDS = (
    "pos yazilim donanim bakim",
    "fiziki pos",
    "pos bakim ucreti",
    "batch komisyonu",
    "pos komisyon",
    "uye isyeri komisyon",
    "batch yatan",
    "pos satis",
    "uye isyeri",
)

FX_PAIR_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(USD|EUR|GBP|CHF)\s*\(\s*(\d+(?:[.,]\d+)?)\s*(?:TL|TRY)\s+kar[şs][ıi]l[ıi][ğg][ıi]\s*\)",
    re.IGNORECASE,
)
FX_DEAL_KEYWORD_RE = re.compile(
    r"d[öo]viz\s+(?:sat[ıi][şs][ıi]?|al[ıi][şs][ıi]?|alim|satim)"
    r"|efektif\s+(?:sat[ıi][şs][ıi]?|al[ıi][şs][ıi]?)"
    r"|kambiyo|arbitraj|fx\s+(?:sat[ıi][şs][ıi]?|al[ıi][şs][ıi]?)",
    re.IGNORECASE,
)

ABBREVIATIONS: tuple[tuple[str, str], ...] = (
    ("ANONİM ŞİRKETİ", "A.Ş."),
    ("ANONIM SIRKETI", "A.Ş."),
    ("LİMİTED ŞİRKETİ", "LTD. ŞTİ."),
    ("LIMITED SIRKETI", "LTD. ŞTİ."),
    ("YETKİLENDİRİLMİŞ", "YETK."),
    ("TİCARET", "TİC."),
    ("SANAYİ", "SAN."),
    ("İNŞAAT", "İNŞ."),
    ("HİZMETLERİ", "HİZM."),
    ("OTOMOTİV", "OTO."),
)

DEFAULT_MAX_DESCRIPTION_LEN = MAX_DESCRIPTION_LENGTH


def strip_toxic_phrases(text: str) -> str:
    """`cari hesaba mahsuben` gibi eşleştirme gürültüsü yaratan toksik kalıpları temizler."""
    if not text:
        return ""
    cleaned = TOXIC_PHRASES_RE.sub(" ", text)
    return strip_edge_punct(MULTI_SPACE_RE.sub(" ", cleaned))


def remove_noise(text: str) -> str:
    """IBAN, V.D./V.N./VKN/TCKN, Sorgu/Ref/Fiş/Müşteri No, şube ve yetim ayırıcıları siler."""
    cleaned = IBAN_RE.sub(" ", text)
    cleaned = _VD_RE.sub(" ", cleaned)
    cleaned = _VN_RE.sub(" ", cleaned)
    cleaned = _QUERY_NO_RE.sub(" ", cleaned)
    cleaned = _BRANCH_LABEL_RE.sub(" ", cleaned)
    cleaned = _BRANCH_SUFFIX_RE.sub(" ", cleaned)
    cleaned = _EMPTY_PARENS_RE.sub(" ", cleaned)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = _ORPHAN_DASH_RE.sub(" - ", cleaned)
    cleaned = MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = strip_edge_punct(cleaned)
    cleaned = re.sub(r"[,:]\s*-", " -", cleaned)
    cleaned = re.sub(r"-\s*[,.:]", "- ", cleaned)
    return strip_edge_punct(MULTI_SPACE_RE.sub(" ", cleaned))


def extract_exchange_rate(text: str) -> tuple[str | None, Decimal | None]:
    """Açıklamadaki döviz kuru ifadesini ve sayısal değerini çıkarır."""
    match = FX_RATE_RE.search(text or "")
    if not match:
        return None, None
    snippet = MULTI_SPACE_RE.sub(" ", match.group(0)).strip()
    num_match = RATE_NUMBER_RE.search(snippet)
    rate = parse_turkish_decimal(num_match.group(0)) if num_match else None
    return snippet, rate


def extract_fx_exchange_details(text: str) -> dict[str, Any] | None:
    """Döviz alım/satım/arbitraj açıklamasından IBAN, FX, TL ve kur bilgilerini çıkarır."""
    if not text or not FX_DEAL_KEYWORD_RE.search(text):
        return None
    ibans = extract_ibans(text)
    pair_match = FX_PAIR_RE.search(text)
    _, rate = extract_exchange_rate(text)
    fx_amount = parse_turkish_decimal(pair_match.group(1)) if pair_match else None
    fx_currency = pair_match.group(2).upper() if pair_match else ""
    tl_amount = parse_turkish_decimal(pair_match.group(3)) if pair_match else None
    return {
        "ibans": ibans,
        "fx_amount": fx_amount,
        "currency": fx_currency,
        "tl_amount": tl_amount,
        "exchange_rate": rate,
    }


def extract_own_company_name(rows: Sequence[Sequence[Any]]) -> str:
    """Ekstrenin ilk 15 satırındaki üst bilgiden firmanın kendi unvanını tespit eder."""
    labels = ("unvan", "firma", "hesap sahibi", "musteri adi", "musteri", "sayin")
    for row in rows[:15]:
        for idx, cell in enumerate(row):
            if cell is None:
                continue
            low = fold_turkish(str(cell)).strip(" :")
            if low in labels:
                for nxt in row[idx + 1 :]:
                    if nxt is not None and str(nxt).strip():
                        return str(nxt).strip()
    return ""


def _same_entity(candidate: str, own_company: str) -> bool:
    if not candidate or not own_company:
        return False
    c_tokens = {
        t for t in re.sub(r"[^a-z0-9 ]+", " ", fold_turkish(candidate)).split() if len(t) > 2
    }
    o_tokens = {
        t for t in re.sub(r"[^a-z0-9 ]+", " ", fold_turkish(own_company)).split() if len(t) > 2
    }
    if not c_tokens or not o_tokens:
        return False
    overlap = len(c_tokens & o_tokens)
    return overlap >= 2 or (overlap / min(len(c_tokens), len(o_tokens))) >= 0.75


def _apply_abbreviations(text: str) -> str:
    result = text
    for long_form, short_form in ABBREVIATIONS:
        result = re.sub(re.escape(long_form), short_form, result, flags=re.IGNORECASE)
    return result


def _clean_party_name(raw: str) -> str:
    cleaned = sanitize_text(raw)
    cleaned = DATE_TIME_NOISE_RE.sub(" ", cleaned)
    cleaned = strip_intermediary_bank_names(cleaned)
    cleaned = LEAD_NOISE_RE.sub("", cleaned.strip())
    cleaned = re.sub(r"\b(?:no['’]?lu|taraf[ıi]na|hesab[ıi]na|tarihli)\b", " ", cleaned, flags=re.I)
    cleaned = _apply_abbreviations(cleaned)
    cleaned = remove_noise(cleaned)
    return strip_edge_punct(sanitize_text(cleaned))


def is_self_transfer_description(text: str, own_company: str = "") -> bool:
    """Gönderen ve alıcının ikisinin de kendi şirketi olduğu virman sinyalini tespit eder."""
    if not text:
        return False
    folded = fold_turkish(text)
    if "sirket hesabina" in folded:
        return True
    if not own_company:
        return False
    amir_m = PARTICIPATION_AMIR_RE.search(text)
    lehdar_m = PARTICIPATION_LEHDAR_RE.search(text)
    if amir_m and lehdar_m:
        return _same_entity(_clean_party_name(amir_m.group(1)), own_company) and _same_entity(
            _clean_party_name(lehdar_m.group(1)), own_company
        )
    return False


def extract_transfer_parties(
    text: str,
    *,
    own_company: str = "",
    direction: str = "out",
) -> tuple[str, str]:
    """Transfer/iade açıklamasından `(karsi_taraf, islem_ozeti)` çiftini çıkarır."""
    if not text:
        return "", ""
    compact = MULTI_SPACE_RE.sub(" ", text.replace("\xa0", " ")).strip()

    fast_m = FAST_GELEN_RE.search(compact)
    if fast_m:
        party = _clean_party_name(fast_m.group(1))
        if party and not _same_entity(party, own_company):
            return party, "Gelen FAST"

    amir_m = PARTICIPATION_AMIR_RE.search(compact)
    lehdar_m = PARTICIPATION_LEHDAR_RE.search(compact)
    if amir_m or lehdar_m:
        sender = _clean_party_name(amir_m.group(1)) if amir_m else ""
        receiver = _clean_party_name(lehdar_m.group(1)) if lehdar_m else ""
        if sender and receiver and own_company:
            if _same_entity(sender, own_company) and _same_entity(receiver, own_company):
                return sender, "Şirket içi virman"
            party = _pick_counterparty(sender, receiver, own_company, direction)
            action = "Gelen transfer" if direction == "in" else "Giden transfer"
            return party, action
        chosen = sender or receiver
        if chosen and not _same_entity(chosen, own_company):
            action = "Gelen transfer" if direction == "in" else "Giden transfer"
            return chosen, action

    refund_m = REFUND_RE.search(compact)
    if refund_m:
        party = _clean_party_name(refund_m.group(1))
        if party and not _same_entity(party, own_company):
            return party, "Giden işlemin iadesi"

    match = IBAN_TRANSFER_RE.search(compact)
    if match:
        sender = _clean_party_name(match.group(1))
        receiver = _clean_party_name(match.group(2))
        party = _pick_counterparty(sender, receiver, own_company, direction)
        action = "Gelen havale" if direction == "in" else "Giden havale"
        return party, action

    v_match = VAKIF_TRANSFER_RE.search(compact)
    if v_match:
        sender = _clean_party_name(v_match.group(1))
        receiver = _clean_party_name(v_match.group(2))
        verb = (v_match.group(3) or "").lower()
        kind = (v_match.group(4) or "transfer").upper()
        eff_dir = "in" if verb == "gelen" else ("out" if verb == "giden" else direction)
        party = _pick_counterparty(sender, receiver, own_company, eff_dir)
        action = f"Gelen {kind}" if eff_dir == "in" else f"Giden {kind}"
        return party, action

    return "", ""


def _pick_counterparty(sender: str, receiver: str, own_company: str, direction: str) -> str:
    if own_company:
        if (
            _same_entity(sender, own_company)
            and receiver
            and not _same_entity(receiver, own_company)
        ):
            return receiver
        if _same_entity(receiver, own_company) and sender and not _same_entity(sender, own_company):
            return sender
    return sender if direction == "in" else (receiver or sender)


def build_clean_description(
    text: str,
    *,
    own_company: str = "",
    direction: str = "out",
    max_len: int = DEFAULT_MAX_DESCRIPTION_LEN,
) -> tuple[str, str]:
    """En üst öncelikli evrensel temizlikle `(counterparty, kisa_temiz_aciklama)` döndürür."""
    raw_safe = sanitize_text(text or "")
    rate_snippet, _ = extract_exchange_rate(raw_safe)
    party, action = extract_transfer_parties(
        raw_safe,
        own_company=own_company,
        direction=direction,
    )
    if party:
        clean_party = strip_edge_punct(
            sanitize_text(
                strip_counterpart_noise(
                    strip_intermediary_bank_names(party),
                    own_company_name=own_company,
                )
            )
        )
        raw_body = (
            f"{clean_party} - {action}" if (clean_party and action) else (clean_party or action)
        )
        cleaned_body = strip_counterpart_noise(
            strip_intermediary_bank_names(raw_body),
            own_company_name=own_company,
        )
        return clean_party, sanitize_description(
            f"{cleaned_body} {rate_snippet}" if rate_snippet else cleaned_body,
            max_len=max_len,
        )
    without_fx, _ = extract_fx_rate_clause(raw_safe)
    cleaned = strip_intermediary_bank_names(without_fx)
    cleaned = strip_counterpart_noise(cleaned, own_company_name=own_company)
    return "", sanitize_description(
        f"{cleaned} {rate_snippet}" if rate_snippet else cleaned,
        max_len=max_len,
    )


def _format_virman_label(
    lowered: str,
    account: str,
    direction: str,
    fx_rate: str | None,
) -> str:
    is_outgoing_or_fx = direction == "out" or fx_rate is not None or "hesabına" in lowered
    if "hesabından" in lowered and fx_rate is None and direction == "in":
        is_outgoing_or_fx = False
    if is_outgoing_or_fx:
        return f"Virman ({account} Hesabına Aktarım)" if account else "Virman (Hesaba Aktarım)"
    return f"Virman ({account} Hesabından Gelen)" if account else "Virman (Hesaptan Gelen)"


def _select_standardized_body(
    raw_text: str,
    fallback_clean: str,
    *,
    party: str,
    direction: str,
    fx_rate: str | None,
    rule_id: str,
) -> str:
    without_fx, _ = extract_fx_rate_clause(raw_text)
    lowered = tr_lower(without_fx)
    folded = fold_turkish(without_fx)
    if any(kw in folded for kw in _POS_KEYWORDS):
        return sanitize_description(without_fx, max_len=240, strip_iban=False)
    if rule_id in ("self_company_virman", "fx_exchange") or any(
        kw in folded for kw in _VIRMAN_KEYWORDS
    ):
        acc_match = _ACCOUNT_NO_RE.search(without_fx)
        account = acc_match.group(1) if acc_match else ""
        return _format_virman_label(lowered, account, direction, fx_rate)
    if any(kw in folded for kw in _SALARY_KEYWORDS):
        period_m = _PERIOD_RE.search(without_fx)
        period = sanitize_text(period_m.group(1)).upper() if period_m else ""
        label = f"{period} MAAŞ ÖDEMESİ" if period else "MAAŞ ÖDEMESİ"
        return f"{party} - {label}" if party else label
    if any(kw in folded for kw in _REFUND_ESCROW_KEYWORDS):
        suffix = "İADE ALMAK ÜZERE EMANET OLARAK GÖNDERİLEN"
        return f"{party} - {suffix}" if party else suffix
    if any(kw in folded for kw in _SWIFT_KEYWORDS):
        return f"{party} - Swift Gelen" if party else "Swift Gelen"
    if party and any(kw in folded for kw in ("fast", "havale", "eft", "cari hesap", "cari odeme")):
        return f"{party} - CARİ HESABA MAHSUBEN"
    return fallback_clean


def format_standardized_description(
    raw_description: str,
    *,
    sanitized_description: str = "",
    counterparty: str = "",
    direction: str = "out",
    rule_id: str = "",
    suffix: str = "",
    max_len: int = MAX_DESCRIPTION_LENGTH,
) -> str:
    """Luca fiş satırı için SQL/e-Defter güvenli, şablonlu ve ≤99 krk açıklama üretir."""
    raw = raw_description or ""
    source_for_fx = raw if FX_RATE_CLAUSE_RE.search(raw) else sanitized_description
    fx_rate, _ = extract_exchange_rate(source_for_fx)
    base_clean = sanitize_description(
        sanitized_description or raw,
        max_len=240,
        strip_iban=True,
    )
    party = _clean_party_name(counterparty) if counterparty else ""
    body = _select_standardized_body(
        raw,
        base_clean,
        party=party,
        direction=direction,
        fx_rate=fx_rate,
        rule_id=rule_id,
    )
    return truncate_with_fx(body, max_len=max_len, fx_rate=fx_rate, suffix=suffix)


def sanitize_description(
    text: str,
    max_len: int = DEFAULT_MAX_DESCRIPTION_LEN,
    strip_iban: bool = True,
) -> str:
    """Açıklamayı SQL/e-Defter/cp1254 güvenli temizler; kelime sınırında FX kurunu korur."""
    if not text:
        return ""
    cleaned = sanitize_text(text)
    cleaned = strip_toxic_phrases(cleaned)
    without_fx, fx_rate = extract_fx_rate_clause(cleaned)
    cleaned = _apply_abbreviations(without_fx)
    cleaned = remove_noise(cleaned) if strip_iban else strip_edge_punct(cleaned)
    cleaned = sanitize_text(cleaned)
    return truncate_with_fx(cleaned, max_len=max_len, fx_rate=fx_rate)


def normalize_matching_key(text: str, *, own_company_name: str = "") -> str:
    """Hafıza ve kural eşleştirmesi için evrensel temizlikten geçmiş deterministik anahtar."""
    without_rate, _ = extract_fx_rate_clause(text or "")
    cleaned = strip_intermediary_bank_names(without_rate)
    cleaned = strip_counterpart_noise(cleaned, own_company_name=own_company_name)
    folded = fold_turkish(cleaned)
    folded = re.sub(r"[^a-z0-9 ]+", " ", folded)
    tokens = [tok for tok in folded.split() if len(tok) > 1]
    return " ".join(tokens[:8])
