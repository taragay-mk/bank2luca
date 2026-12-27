"""Banka açıklamalarını temizleme, karşı taraf çıkarımı, FX detay ve kur koruma modülü."""

from __future__ import annotations

import re
from collections.abc import Sequence
from decimal import Decimal
from typing import Any

from bank2luca.bank_registry import strip_intermediary_bank_names
from bank2luca.normalization import IBAN_RE, TOXIC_PHRASES_RE, extract_ibans
from bank2luca.tabular import fold_turkish, parse_turkish_decimal

UNSAFE_SQL_CHARS_RE = re.compile(r"['\"\\;%]+")
MULTI_SPACE_RE = re.compile(r"\s+")
FX_RATE_RE = re.compile(
    r"(d[öo]viz\s+(?:al[ıi][şs]|sat[ıi][şs])\s+kur[u:]?\s*[:=]?\s*\d+(?:[.,]\d{1,6})?"
    r"|i[şs]lem\s+kuru\s*[:=]?\s*\d+(?:[.,]\d{1,8})?"
    r"|kur\s*[:=]\s*\d+(?:[.,]\d{1,8})?)",
    re.IGNORECASE,
)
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


def strip_toxic_phrases(text: str) -> str:
    """`cari hesaba mahsuben` gibi eşleştirme gürültüsü yaratan toksik kalıpları temizler."""
    if not text:
        return ""
    cleaned = TOXIC_PHRASES_RE.sub(" ", text)
    return MULTI_SPACE_RE.sub(" ", cleaned).strip(" -|,.:/")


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

DEFAULT_MAX_DESCRIPTION_LEN = 99


def extract_exchange_rate(text: str) -> tuple[str | None, Decimal | None]:
    """Açıklamadaki döviz kuru ifadesini ve sayısal değerini çıkarır."""
    match = FX_RATE_RE.search(text)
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


def _clean_party_name(raw: str) -> str:
    cleaned = IBAN_RE.sub(" ", raw)
    cleaned = DATE_TIME_NOISE_RE.sub(" ", cleaned)
    cleaned = strip_intermediary_bank_names(cleaned)
    cleaned = LEAD_NOISE_RE.sub("", cleaned.strip())
    cleaned = re.sub(r"\b(?:no['’]?lu|taraf[ıi]na|hesab[ıi]na|tarihli)\b", " ", cleaned, flags=re.I)
    cleaned = UNSAFE_SQL_CHARS_RE.sub(" ", cleaned)
    cleaned = _apply_abbreviations(cleaned)
    return MULTI_SPACE_RE.sub(" ", cleaned).strip(" -|,.:/")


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
    """Ön temizlikle `(counterparty, kisa_temiz_aciklama)` döndürür."""
    clean_input = strip_toxic_phrases(text or "")
    party, action = extract_transfer_parties(
        clean_input,
        own_company=own_company,
        direction=direction,
    )
    rate_snippet, _ = extract_exchange_rate(clean_input)
    if party:
        head = f"{party} - {action}" if action else party
        if rate_snippet:
            return party, sanitize_description(f"{head} {rate_snippet}", max_len=max_len)
        return party, sanitize_description(head, max_len=max_len)
    cleaned = DATE_TIME_NOISE_RE.sub(" ", clean_input)
    cleaned = strip_intermediary_bank_names(cleaned)
    return "", sanitize_description(cleaned, max_len=max_len)


def _apply_abbreviations(text: str) -> str:
    result = text
    for long_form, short_form in ABBREVIATIONS:
        result = re.sub(re.escape(long_form), short_form, result, flags=re.IGNORECASE)
    return result


def sanitize_description(
    text: str,
    max_len: int = DEFAULT_MAX_DESCRIPTION_LEN,
    strip_iban: bool = True,
) -> str:
    """Açıklamayı Luca güvenli karakter kümesine temizler, döviz kurunu korur."""
    if not text:
        return ""
    cleaned = strip_toxic_phrases(text.replace("\xa0", " ").replace("\r", " ").replace("\n", " "))
    rate_snippet, _ = extract_exchange_rate(cleaned)
    if rate_snippet:
        cleaned = FX_RATE_RE.sub("", cleaned)

    cleaned = UNSAFE_SQL_CHARS_RE.sub(" ", cleaned)
    if strip_iban:
        cleaned = IBAN_RE.sub("", cleaned)
    cleaned = _apply_abbreviations(cleaned)
    cleaned = MULTI_SPACE_RE.sub(" ", cleaned).strip(" -|,.:")

    if not rate_snippet:
        return cleaned[:max_len].strip()

    safe_rate = MULTI_SPACE_RE.sub(" ", UNSAFE_SQL_CHARS_RE.sub(" ", rate_snippet)).strip()
    if len(safe_rate) >= max_len:
        return safe_rate[:max_len]

    budget = max_len - len(safe_rate) - 1
    if budget <= 0:
        return safe_rate
    prefix = cleaned[:budget].rstrip(" -|,.:")
    return f"{prefix} {safe_rate}".strip() if prefix else safe_rate


def normalize_matching_key(text: str) -> str:
    """Hafıza ve kural eşleştirmesi için deterministik açıklama anahtarı üretir."""
    without_rate = FX_RATE_RE.sub(" ", text) if text else ""
    base = sanitize_description(without_rate, max_len=240, strip_iban=True)
    folded = fold_turkish(base)
    folded = re.sub(r"\b\d{6,}\b", " ", folded)
    folded = re.sub(r"[^a-z0-9 ]+", " ", folded)
    tokens = [tok for tok in folded.split() if len(tok) > 1]
    return " ".join(tokens[:8])
