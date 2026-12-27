"""Banka açıklamalarını temizleme, kısaltma ve kur bilgisini koruma modülü."""

from __future__ import annotations

import re
from decimal import Decimal

from bank2luca.tabular import fold_turkish, parse_turkish_decimal

UNSAFE_SQL_CHARS_RE = re.compile(r"['\"\\;%]+")
MULTI_SPACE_RE = re.compile(r"\s+")
IBAN_RE = re.compile(r"\bTR\d{2}[\s\-]?(?:\d{4}[\s\-]?){5}\d{2}\b", re.IGNORECASE)
FX_RATE_RE = re.compile(
    r"(d[öo]viz\s+(?:al[ıi][şs]|sat[ıi][şs])\s+kur[u:]?\s*[:=]?\s*\d+(?:[.,]\d{1,6})?"
    r"|kur\s*[:=]\s*\d+(?:[.,]\d{1,6})?)",
    re.IGNORECASE,
)
RATE_NUMBER_RE = re.compile(r"\d+(?:[.,]\d{1,6})?")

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
    cleaned = text.replace("\xa0", " ").replace("\r", " ").replace("\n", " ")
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
    base = sanitize_description(text, max_len=240, strip_iban=True)
    folded = fold_turkish(base)
    folded = re.sub(r"\b\d{6,}\b", " ", folded)
    folded = re.sub(r"[^a-z0-9 ]+", " ", folded)
    tokens = [tok for tok in folded.split() if len(tok) > 1]
    return " ".join(tokens[:8])
