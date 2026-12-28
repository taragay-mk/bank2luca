"""Luca SQL, GİB e-Defter XML, cp1254 metin güvenliği, Evrak No ve 99 krk FX kısaltma."""

from __future__ import annotations

import math
import re
from decimal import Decimal, InvalidOperation
from typing import Any

_LEADING_SHORT_REF_RE = re.compile(r"^\.\.+\d+")

MAX_DESCRIPTION_LENGTH = 99

# Luca "Banka SQL Exception (Update)" veya CSV yapısını bozan karakterler
_SQL_FORBIDDEN_RE = re.compile(r"['\"\\;%]+")

# XML 1.0 geçersiz C0/C1 kontrol, surrogate, non-character ve görünmez Unicode karakterler
_CONTROL_AND_INVISIBLE_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"
    r"\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f"
    r"\ud800-\udfff\ufeff\ufffe\uffff]+"
)

# XML / GİB e-Defter / Luca E-Defter Yardımcısı tarafından işaretlenen karakterler
_AMP_BETWEEN_RE = re.compile(r"(?<=[^\s&])\s*&+\s*(?=[^\s&])")
_EDEFTER_SPACE_RE = re.compile(r"[<>|]+")
_EDEFTER_FORBIDDEN_RE = re.compile(r"[<>&{}\[\]~`^|\ufffd]+")

_WHITESPACE_RE = re.compile(r"[\r\n\t\xa0\u2007\u202f]+")
_MULTI_SPACE_RE = re.compile(r" {2,}")

_UNICODE_REPLACEMENTS = str.maketrans(
    {
        "\u20ba": "TL",  # ₺
        "\u20ac": "EUR",  # €
        "\u2018": "",  # ‘
        "\u2019": "",  # ’
        "\u201c": "",  # “
        "\u201d": "",  # ”
        "\u2013": "-",  # –
        "\u2014": "-",  # —
        "\u2026": "...",  # …
    }
)

_TR_LOWER_MAP = str.maketrans({"I": "ı", "İ": "i"})
_TR_UPPER_MAP = str.maketrans({"i": "İ", "ı": "I"})

_UNSAFE_EDEFTER_CHECK_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"
    r"\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u206f"
    r"\ud800-\udfff\ufeff\ufffd\ufffe\uffff"
    r"'\"\\;%<>&{}\[\]~`^|]"
)

_SCIENTIFIC_OR_DOT_ZERO_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?[eE][+-]?\d+$|^[+-]?\d+\.0+$")

# Sona gelen Türkçe kısaltma noktaları strip_edge_punct sırasında korunur
_PRESERVED_DOT_SUFFIX_RE = re.compile(
    r"(?:A\.Ş\.|LTD\.\s*ŞTİ\.|ŞTİ\.|YETK\.|TİC\.|SAN\.|İNŞ\.|HİZM\.|OTO\.)$",
    re.IGNORECASE,
)

# Döviz alış/satış veya işlem kuru ifadeleri (kısaltmada asla kesilmez)
FX_RATE_CLAUSE_RE = re.compile(
    r"(?:d[öoÖO]v[İiIı]z\s+(?:al[ıiİI][şsŞS]|sat[ıiİI][şsŞS])\s+kur[u:]?\s*[:=]?\s*\d+(?:[.,]\d{1,6})?"
    r"|d[öoÖO]v[İiIı]z\s+(?:al[ıiİI][şsŞS]|sat[ıiİI][şsŞS])\s*/\s*\d+[.,]\d{1,8}"
    r"|i[şsŞS]lem\s+kuru\s*[:=]?\s*\d+(?:[.,]\d{1,8})?"
    r"|\b1\s*(?:USD|EUR|GBP|CHF)\s*=\s*\d+[.,]\d{1,8}"
    r"|(?<!\w)kur(?:u)?\s*[:=]\s*\d+(?:[.,]\d{1,8})?"
    r"|(?<!\w)kur(?:u)?\s+\d+[.,]\d{1,8})",
    re.IGNORECASE | re.UNICODE,
)


def tr_lower(text: str) -> str:
    """Türkçe `I -> ı`, `İ -> i` kurallarına göre küçük harfe dönüştürür."""
    return text.translate(_TR_LOWER_MAP).lower()


def tr_upper(text: str) -> str:
    """Türkçe `i -> İ`, `ı -> I` kurallarına göre büyük harfe dönüştürür."""
    return text.translate(_TR_UPPER_MAP).upper()


def normalize_symbols(text: str) -> str:
    """Para birimi sembollerini ve Unicode noktalama işaretlerini normalize eder."""
    return text.translate(_UNICODE_REPLACEMENTS)


def strip_control_chars(text: str) -> str:
    """XML 1.0 geçersiz kontrol karakterlerini, surrogate ve görünmez işaretleri siler."""
    return _CONTROL_AND_INVISIBLE_RE.sub("", text)


def normalize_whitespace(text: str) -> str:
    """Satır sonu, sekme ve kırılmaz boşlukları tek boşluğa indirger."""
    text = normalize_symbols(text)
    text = strip_control_chars(text)
    text = _WHITESPACE_RE.sub(" ", text)
    text = _MULTI_SPACE_RE.sub(" ", text)
    return text.strip()


def strip_sql_forbidden(text: str) -> str:
    """Luca SQL hatasına ve CSV bozulmasına yol açan karakterleri temizler."""
    return _SQL_FORBIDDEN_RE.sub("", text)


def strip_edefter_forbidden(text: str, *, replace_amp_with_ve: bool = True) -> str:
    """GİB e-Defter / XML denetiminde reddedilen karakterleri temizler."""
    text = strip_control_chars(text)
    if replace_amp_with_ve:
        text = _AMP_BETWEEN_RE.sub(" ve ", text)
        text = _EDEFTER_SPACE_RE.sub(" ", text)
    return _EDEFTER_FORBIDDEN_RE.sub("", text)


def sanitize_cp1254(text: str) -> str:
    """Ortak sembolleri normalize eder ve `cp1254` dışındaki nadir karakterleri düşürür."""
    text = normalize_symbols(text)
    try:
        text.encode("cp1254")
        return text
    except UnicodeEncodeError:
        return text.encode("cp1254", errors="ignore").decode("cp1254")


def sanitize_text(text: str) -> str:
    """Serbest metin için Luca SQL + GİB e-Defter XML + cp1254 tam temizlik hattı."""
    if not text:
        return ""
    cleaned = normalize_symbols(text)
    cleaned = strip_control_chars(cleaned)
    cleaned = strip_sql_forbidden(cleaned)
    cleaned = strip_edefter_forbidden(cleaned, replace_amp_with_ve=True)
    cleaned = normalize_whitespace(cleaned)
    return sanitize_cp1254(cleaned)


def sanitize_identifier(text: str) -> str:
    """Kimlik/Evrak No alanları için `&` -> `ve` dönüşümü yapmadan temizlik uygular."""
    if not text:
        return ""
    cleaned = normalize_symbols(text)
    cleaned = strip_control_chars(cleaned)
    cleaned = strip_sql_forbidden(cleaned)
    cleaned = strip_edefter_forbidden(cleaned, replace_amp_with_ve=False)
    cleaned = normalize_whitespace(cleaned)
    return sanitize_cp1254(cleaned)


def is_edefter_safe(text: str) -> bool:
    """Metinde SQL, XML/e-Defter veya `cp1254` uyumsuz karakter yoksa `True` döndürür."""
    if _UNSAFE_EDEFTER_CHECK_RE.search(text):
        return False
    try:
        text.encode("cp1254")
    except UnicodeEncodeError:
        return False
    return True


def _format_decimal_plain(dec: Decimal) -> str:
    if dec == dec.to_integral_value():
        return str(int(dec))
    return format(dec, "f").rstrip("0").rstrip(".")


def normalize_doc_no(value: Any) -> str:
    """Evrak numarasını bilimsel gösterim veya `.0` eki olmadan düz metne çevirir."""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return ""
        return str(int(value)) if value.is_integer() else _format_decimal_plain(Decimal(str(value)))
    if isinstance(value, Decimal):
        return _format_decimal_plain(value)

    raw = normalize_whitespace(str(value))
    if not raw:
        return ""
    if _SCIENTIFIC_OR_DOT_ZERO_RE.match(raw):
        try:
            return _format_decimal_plain(Decimal(raw))
        except InvalidOperation:
            pass
    return raw


def clean_doc_no(value: Any) -> str:
    """Evrak/referans numarasını normalize edip SQL/e-Defter/cp1254 güvenli hale getirir."""
    if isinstance(value, str):
        value = sanitize_identifier(value)
    return sanitize_identifier(normalize_doc_no(value))


def strip_edge_punct(text: str) -> str:
    """Baştaki/sondaki artık ayırıcıları temizler; kısaltma ve `..4415` noktalarını korur."""
    text = text.lstrip(" ,-:/")
    while text.startswith(".") and not _LEADING_SHORT_REF_RE.match(text):
        text = text[1:].lstrip(" ,-:/")
    text = text.rstrip(" ,-:/")
    while text.endswith(".") and not _PRESERVED_DOT_SUFFIX_RE.search(text):
        text = text[:-1].rstrip(" ,-:/")
    return text


def extract_fx_rate_clause(text: str) -> tuple[str, str | None]:
    """Temizlik/kısaltma öncesi döviz kuru ifadesini metinden ayırır."""
    normalized = sanitize_text(text)
    match = FX_RATE_CLAUSE_RE.search(normalized)
    if not match:
        return normalized, None
    fx_rate = normalize_whitespace(match.group(0))
    without = (normalized[: match.start()] + " " + normalized[match.end() :]).strip()
    without = strip_edge_punct(_MULTI_SPACE_RE.sub(" ", without))
    return without, fx_rate


def _shorten_prefix(prefix: str, max_len: int) -> str:
    if max_len <= 0:
        return ""
    prefix = strip_edge_punct(prefix)
    if len(prefix) <= max_len:
        return prefix
    cut = prefix[:max_len]
    last_space = cut.rfind(" ")
    if last_space >= max(10, int(max_len * 0.7)):
        candidate = strip_edge_punct(cut[:last_space])
        if candidate:
            return candidate
    return strip_edge_punct(cut)


def truncate_with_fx(
    text: str,
    max_len: int = MAX_DESCRIPTION_LENGTH,
    *,
    fx_rate: str | None = None,
    suffix: str = "",
) -> str:
    """Metni kelime sınırından `max_len` içine sığdırır; FX kuru ve `suffix` asla kesilmez."""
    cleaned = sanitize_text(text)
    clean_suffix = sanitize_text(suffix) if suffix else ""

    if fx_rate is None:
        prefix, extracted_fx = extract_fx_rate_clause(cleaned)
        fx_rate = extracted_fx
    else:
        fx_rate = sanitize_text(fx_rate)
        prefix = cleaned.replace(fx_rate, " ") if fx_rate else cleaned
        prefix, _ = extract_fx_rate_clause(prefix)
        prefix = strip_edge_punct(normalize_whitespace(prefix))

    tail_parts = [part for part in (fx_rate, clean_suffix) if part]
    if not tail_parts:
        return _shorten_prefix(cleaned, max_len)

    tail = " ".join(tail_parts)
    if len(tail) >= max_len:
        return tail[:max_len]
    if not prefix:
        return tail

    budget = max_len - 1 - len(tail)
    short_prefix = _shorten_prefix(prefix, budget)
    return f"{short_prefix} {tail}" if short_prefix else tail
