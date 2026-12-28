"""Banka açıklamalarını temizleme, karşı taraf çıkarımı, FX detay ve standart şablonlar."""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from bank2luca.bank_registry import strip_intermediary_bank_names
from bank2luca.models import BANK_FEE_RULE_IDS, VIRMAN_RULE_IDS
from bank2luca.normalization import (
    TOXIC_PHRASES_RE,
    extract_core_company_tokens,
    extract_ibans,
    fuzzy_token_overlap,
    strip_counterpart_noise,
)
from bank2luca.tabular import fold_turkish, parse_turkish_decimal
from bank2luca.text_safety import (
    FX_RATE_CLAUSE_RE,
    MAX_DESCRIPTION_LENGTH,
    extract_fx_rate_clause,
    sanitize_text,
    strip_edge_punct,
    truncate_with_fx,
)

MULTI_SPACE_RE = re.compile(r"\s+")
_NON_ALNUM_SPACE_RE = re.compile(r"[^a-z0-9 ]+")
FX_RATE_RE = FX_RATE_CLAUSE_RE
RATE_NUMBER_RE = re.compile(r"\d+(?:[.,]\d{1,8})?")

# Transfer ve iade kalıpları
VAKIF_TRANSFER_RE = re.compile(
    r"(?:tarihli\s+)?(?:sorgu\s+(?:no['’]?lu|nolu|numaral[ıiİI])\s+)?(.+?)\s+"
    r"hesab[ıiİI]ndan\s+(.+?)\s+hesab[ıiİI]na"
    r"(?:\s+(giden|gelen))?(?:\s+(FAST|EFT|HAVALE))?",
    re.IGNORECASE,
)
TARAFINDAN_TRANSFER_RE = re.compile(
    r"(?:sorgu\s+numaral[ıiİI]|sorgu\s+no['’]?lu)\s+(.+?)\s+taraf[ıiİI]ndan\s+(.+?)\s+"
    r"taraf[ıiİI]na\s+(gelen|giden)?\s*(FAST|EFT|HAVALE|TRANSFER)?",
    re.IGNORECASE | re.UNICODE,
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

_SALARY_KEYWORDS = ("maas", "ucret odemesi", "personel odemesi")
_REFUND_ESCROW_KEYWORDS = ("iade almak uzere", "emanet olarak gonderilen")
_SWIFT_KEYWORDS = ("swift", "ihracat bedeli", "ihracat bedel")
_CONCISE_BANK_FEE_KEYWORDS = ("bsmv", "ucret", "komisyon", "masraf", "kkdf")
_TAX_CONTEXT_KEYWORDS = (
    "haciz",
    "bloke",
    "damga",
    "kdv",
    "mtv",
    "muhtasar",
    "gecici vergi",
    "kurumlar",
    "stopaj",
    "harc",
    "vergi",
    "ceza",
    "tevkifat",
)
_SATIS_BEFORE_KEEP = frozenset({"doviz", "efektif", "pos", "kambiyo", "fx"})
_SATIS_AFTER_KEEP = frozenset({"iade", "iadesi"})
_BARE_SATIS_RE = re.compile(r"\bsat[ıiİI][şsŞS]\b", re.IGNORECASE | re.UNICODE)
_GIB_TOKEN_RE = re.compile(r"\bg[ıiİI]b\b\.?", re.IGNORECASE | re.UNICODE)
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

DEFAULT_MAX_DESCRIPTION_LEN = MAX_DESCRIPTION_LENGTH


def strip_toxic_phrases(text: str) -> str:
    """`cari hesaba mahsuben` gibi eşleştirme gürültüsü yaratan toksik kalıpları temizler."""
    if not text:
        return ""
    return strip_edge_punct(MULTI_SPACE_RE.sub(" ", TOXIC_PHRASES_RE.sub(" ", text)))


def remove_noise(text: str) -> str:
    """Tek doğruluk kaynağı `strip_counterpart_noise` için ince sarmalayıcı."""
    return strip_counterpart_noise(text)


def extract_exchange_rate(text: str) -> tuple[str | None, Decimal | None]:
    """Açıklamadaki döviz kuru ifadesini ve sayısal değerini çıkarır."""
    match = FX_RATE_RE.search(text or "")
    if not match:
        return None, None
    snippet = MULTI_SPACE_RE.sub(" ", match.group(0)).strip()
    num_match = RATE_NUMBER_RE.search(snippet)
    rate = (
        parse_turkish_decimal(num_match.group(0), allow_thousands_dot=False) if num_match else None
    )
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
        t for t in _NON_ALNUM_SPACE_RE.sub(" ", fold_turkish(candidate)).split() if len(t) > 2
    }
    o_tokens = {
        t for t in _NON_ALNUM_SPACE_RE.sub(" ", fold_turkish(own_company)).split() if len(t) > 2
    }
    if not c_tokens or not o_tokens:
        return False
    overlap = len(c_tokens & o_tokens)
    return overlap >= 2 or (overlap / min(len(c_tokens), len(o_tokens))) >= 0.75


def is_same_core_entity(candidate: str, own_company: str) -> bool:
    """Çekirdek unvan token'larına göre (tek-harf toleranslı) aynı şirket kontrolü."""
    if not candidate or not own_company:
        return False
    c_tokens = extract_core_company_tokens(candidate)
    o_tokens = extract_core_company_tokens(own_company)
    if not c_tokens or not o_tokens:
        return False
    matched = fuzzy_token_overlap(c_tokens, o_tokens)
    overlap = len(matched)
    if matched == c_tokens and overlap >= min(2, len(o_tokens)):
        return True
    return (overlap / max(len(c_tokens), len(o_tokens))) >= 0.75


def _clean_party_name(raw: str) -> str:
    cleaned = sanitize_text(raw)
    cleaned = strip_intermediary_bank_names(cleaned)
    cleaned = strip_counterpart_noise(cleaned)
    return strip_edge_punct(sanitize_text(cleaned))


def _is_both_own_company(sender: str, receiver: str, own_company: str) -> bool:
    return bool(
        sender
        and receiver
        and own_company
        and is_same_core_entity(sender, own_company)
        and is_same_core_entity(receiver, own_company)
    )


def extract_sender_and_receiver(text: str) -> tuple[str, str]:
    """Transfer açıklamasından `(gönderen, alıcı)` çiftini temizlenmiş olarak çıkarır."""
    if not text:
        return "", ""
    # Hızlı ön-eleme: transfer işaretçisi yoksa 4 karmaşık regex'i ve backtracking'i atla.
    folded = fold_turkish(text)
    has_amir_lhd = ("amir" in folded or "amr" in folded) and ("lehdar" in folded or "lhd" in folded)
    has_hesab = "hesabindan" in folded and "hesabina" in folded
    has_taraf = "tarafindan" in folded and "tarafina" in folded
    if not (has_amir_lhd or has_hesab or has_taraf):
        return "", ""

    compact = MULTI_SPACE_RE.sub(" ", text.replace("\xa0", " ")).strip()
    if has_amir_lhd:
        amir_m = PARTICIPATION_AMIR_RE.search(compact)
        lehdar_m = PARTICIPATION_LEHDAR_RE.search(compact)
        if amir_m and lehdar_m:
            return _clean_party_name(amir_m.group(1)), _clean_party_name(lehdar_m.group(1))

    patterns: list[re.Pattern[str]] = []
    if has_hesab:
        patterns.extend((IBAN_TRANSFER_RE, VAKIF_TRANSFER_RE))
    if has_taraf:
        patterns.append(TARAFINDAN_TRANSFER_RE)
    for pattern in patterns:
        match = pattern.search(compact)
        if match:
            return _clean_party_name(match.group(1)), _clean_party_name(match.group(2))

    return "", ""


def is_same_company_sender_and_receiver(text: str, own_company: str) -> bool:
    """Açıklamadaki gönderen ve alıcı ikisi de işlenen şirketle eşleşiyorsa True döndürür."""
    if not text or not own_company:
        return False
    sender, receiver = extract_sender_and_receiver(text)
    return _is_both_own_company(sender, receiver, own_company)


def is_self_transfer_description(text: str, own_company: str = "") -> bool:
    """Gönderen ve alıcının ikisinin de kendi şirketi olduğu transferi tespit eder."""
    if not text:
        return False
    sender, receiver = extract_sender_and_receiver(text)
    if sender and receiver:
        return _is_both_own_company(sender, receiver, own_company)
    return "sirket hesabina" in fold_turkish(text)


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


def _extract_directional_match(
    compact: str,
    pattern: re.Pattern[str],
    own_company: str,
    direction: str,
) -> tuple[str, str] | None:
    match = pattern.search(compact)
    if not match:
        return None
    sender = _clean_party_name(match.group(1))
    receiver = _clean_party_name(match.group(2))
    verb = (match.group(3) or "").lower()
    kind = (match.group(4) or "transfer").upper()
    if _is_both_own_company(sender, receiver, own_company):
        return sender, "Şirket içi virman"
    eff_dir = "in" if verb == "gelen" else ("out" if verb == "giden" else direction)
    party = _pick_counterparty(sender, receiver, own_company, eff_dir)
    action = f"Gelen {kind}" if eff_dir == "in" else f"Giden {kind}"
    return party, action


def _extract_participation_parties(
    compact: str,
    own_company: str,
    direction: str,
) -> tuple[str, str] | None:
    amir_m = PARTICIPATION_AMIR_RE.search(compact)
    lehdar_m = PARTICIPATION_LEHDAR_RE.search(compact)
    if not (amir_m or lehdar_m):
        return None
    sender = _clean_party_name(amir_m.group(1)) if amir_m else ""
    receiver = _clean_party_name(lehdar_m.group(1)) if lehdar_m else ""
    if sender and receiver and own_company:
        if _is_both_own_company(sender, receiver, own_company):
            return sender, "Şirket içi virman"
        party = _pick_counterparty(sender, receiver, own_company, direction)
        return party, "Gelen transfer" if direction == "in" else "Giden transfer"
    chosen = sender or receiver
    if chosen and not _same_entity(chosen, own_company):
        return chosen, "Gelen transfer" if direction == "in" else "Giden transfer"
    return None


def _extract_fast_or_refund(
    compact: str,
    own_company: str,
) -> tuple[str, str] | None:
    fast_m = FAST_GELEN_RE.search(compact)
    if fast_m:
        party = _clean_party_name(fast_m.group(1))
        if party and not _same_entity(party, own_company):
            return party, "Gelen FAST"
    refund_m = REFUND_RE.search(compact)
    if refund_m:
        party = _clean_party_name(refund_m.group(1))
        if party and not _same_entity(party, own_company):
            return party, "Giden işlemin iadesi"
    return None


def _extract_iban_transfer(
    compact: str,
    own_company: str,
    direction: str,
) -> tuple[str, str] | None:
    match = IBAN_TRANSFER_RE.search(compact)
    if not match:
        return None
    sender = _clean_party_name(match.group(1))
    receiver = _clean_party_name(match.group(2))
    if _is_both_own_company(sender, receiver, own_company):
        return sender, "Şirket içi virman"
    party = _pick_counterparty(sender, receiver, own_company, direction)
    action = "Gelen havale" if direction == "in" else "Giden havale"
    return party, action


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

    fast_or_refund = _extract_fast_or_refund(compact, own_company)
    if fast_or_refund is not None:
        return fast_or_refund

    part_hit = _extract_participation_parties(compact, own_company, direction)
    if part_hit is not None:
        return part_hit

    iban_hit = _extract_iban_transfer(compact, own_company, direction)
    if iban_hit is not None:
        return iban_hit

    for pattern in (VAKIF_TRANSFER_RE, TARAFINDAN_TRANSFER_RE):
        hit = _extract_directional_match(compact, pattern, own_company, direction)
        if hit is not None:
            return hit

    return "", ""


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
        cleaned_body = (
            f"{clean_party} - {action}" if (clean_party and action) else (clean_party or action)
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


def _strip_contextual_display_noise(text: str) -> str:
    """Luca çıktı katmanında bağlamlı `GİB` ve kanal artığı `SATIŞ` etiketlerini temizler."""
    if not text:
        return ""
    cleaned = text
    folded = fold_turkish(cleaned)
    if any(kw in folded for kw in _TAX_CONTEXT_KEYWORDS):
        cleaned = _GIB_TOKEN_RE.sub(" ", cleaned)

    parts: list[str] = []
    pos = 0
    for match in _BARE_SATIS_RE.finditer(cleaned):
        before_words = fold_turkish(cleaned[: match.start()]).split()[-3:]
        after_words = fold_turkish(cleaned[match.end() :]).split()[:1]
        keep = bool(set(before_words) & _SATIS_BEFORE_KEEP) or (
            bool(after_words) and after_words[0] in _SATIS_AFTER_KEEP
        )
        parts.append(cleaned[pos : match.start()])
        parts.append(match.group(0) if keep else " ")
        pos = match.end()
    parts.append(cleaned[pos:])
    return strip_edge_punct(MULTI_SPACE_RE.sub(" ", "".join(parts)))


def _select_standardized_body(
    raw_text: str,
    fallback_clean: str,
    *,
    party: str,
    rule_id: str,
    own_company_name: str = "",
) -> str:
    if rule_id in VIRMAN_RULE_IDS or (
        own_company_name and is_same_company_sender_and_receiver(raw_text, own_company_name)
    ):
        return "Virman"
    without_fx, _ = extract_fx_rate_clause(raw_text)
    folded = fold_turkish(without_fx)
    if any(kw in folded for kw in _POS_KEYWORDS):
        return sanitize_description(without_fx, max_len=240, strip_iban=False)
    if rule_id in BANK_FEE_RULE_IDS:
        clean_folded = fold_turkish(fallback_clean)
        if (
            fallback_clean
            and len(fallback_clean) <= 40
            and any(kw in clean_folded for kw in _CONCISE_BANK_FEE_KEYWORDS)
        ):
            return fallback_clean
        return "Banka Masraf / Komisyon"
    if any(kw in folded for kw in _SALARY_KEYWORDS):
        period_m = _PERIOD_RE.search(without_fx)
        period = sanitize_text(period_m.group(1)).upper() if period_m else ""
        label = f"{period} MAAŞ" if period else "MAAŞ"
        return f"{party} - {label}" if party else (fallback_clean or label)
    if any(kw in folded for kw in _REFUND_ESCROW_KEYWORDS):
        suffix = "İADE EMANET"
        return f"{party} - {suffix}" if party else suffix
    if any(kw in folded for kw in _SWIFT_KEYWORDS):
        return f"{party} - Swift" if party else "Swift"
    return fallback_clean or party


def format_standardized_description(
    raw_description: str,
    *,
    sanitized_description: str = "",
    counterparty: str = "",
    direction: str = "out",
    rule_id: str = "",
    own_company_name: str = "",
    suffix: str = "",
    max_len: int = MAX_DESCRIPTION_LENGTH,
) -> str:
    """Luca fiş satırı için SQL/e-Defter güvenli, şablonlu ve ≤99 krk açıklama üretir."""
    del direction
    raw = raw_description or ""
    source_for_fx = raw if FX_RATE_CLAUSE_RE.search(raw) else sanitized_description
    fx_rate, _ = extract_exchange_rate(source_for_fx)
    base_clean = sanitize_description(
        sanitized_description or raw,
        max_len=240,
        strip_iban=True,
    )
    base_clean = _strip_contextual_display_noise(base_clean)
    party = _clean_party_name(counterparty) if counterparty else ""
    body = _select_standardized_body(
        raw,
        base_clean,
        party=party,
        rule_id=rule_id,
        own_company_name=own_company_name,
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
    without_fx, fx_rate = extract_fx_rate_clause(cleaned)
    cleaned = strip_counterpart_noise(without_fx) if strip_iban else strip_edge_punct(without_fx)
    cleaned = sanitize_text(cleaned)
    return truncate_with_fx(cleaned, max_len=max_len, fx_rate=fx_rate)


def normalize_matching_key(text: str, *, own_company_name: str = "") -> str:
    """Hafıza ve kural eşleştirmesi için evrensel temizlikten geçmiş deterministik anahtar."""
    without_rate, _ = extract_fx_rate_clause(text or "")
    cleaned = strip_intermediary_bank_names(without_rate)
    cleaned = strip_counterpart_noise(cleaned, own_company_name=own_company_name)
    folded = fold_turkish(cleaned)
    folded = _NON_ALNUM_SPACE_RE.sub(" ", folded)
    tokens = [tok for tok in folded.split() if len(tok) > 1]
    return " ".join(tokens[:8])
