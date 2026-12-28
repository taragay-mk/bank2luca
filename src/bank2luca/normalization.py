"""Ortak Türkçe metin, şirket unvanı, IBAN normalizasyonu ve evrensel açıklama temizliği."""

from __future__ import annotations

import re
from collections.abc import Iterable
from difflib import SequenceMatcher
from functools import lru_cache

from bank2luca.tabular import fold_turkish
from bank2luca.text_safety import strip_edge_punct, tr_upper

_NON_ALNUM_SPACE_RE = re.compile(r"[^a-z0-9 ]+")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_STANDALONE_DOT_RE = re.compile(r"(?<![\d.])\.(?!\d|\.)")
_MULTI_SPACE_RE = re.compile(r"\s+")

IBAN_RE = re.compile(r"\bTR\d{2}[\s\-]?(?:\d{4}[\s\-]?){5}\d{2}\b", re.IGNORECASE)
IBAN_COMPACT_RE = re.compile(r"TR\d{2}[\s\-]?(?:\d{4}[\s\-]?){5}\d{2}", re.IGNORECASE)
IBAN_INLINE_RE = re.compile(
    r"TR\d{2}[\s\r\n\-]*(?:[\d*]{4}[\s\r\n\-]*){4,6}[\d*]{1,4}",
    re.IGNORECASE,
)
SPLIT_IBAN_RE = re.compile(
    r"TR\d{2}(?:[\s\r\n\-]*[\d*]{4}){4,6}[\s\r\n\-]*[\d*]{1,4}",
    re.IGNORECASE,
)
TRAILING_MASKED_IBAN_RE = re.compile(r"(TR\d{10,22})\*{2,}", re.IGNORECASE)
MASKED_IBAN_RE = re.compile(r"(TR\d{2})\s*\*+\s*(\d{2,6})", re.IGNORECASE)

LEGAL_SUFFIX_STOP_WORDS = frozenset(
    {
        "a",
        "s",
        "as",
        "anonim",
        "sirketi",
        "sirket",
        "ltd",
        "sti",
        "limited",
        "tic",
        "ticaret",
        "san",
        "sanayi",
        "ve",
        "ile",
        "t",
        "o",
        "tao",
        "turk",
        "turkiye",
    }
)

COMPANY_STOP_WORDS = LEGAL_SUFFIX_STOP_WORDS | frozenset(
    {
        "ins",
        "hizm",
        "ith",
        "ihr",
        "ithalat",
        "ihracat",
        "ic",
        "dis",
        "odeme",
        "odemesi",
        "tahsilat",
        "tahsilati",
        "havale",
        "eft",
        "fast",
        "fatura",
        "ft",
        "no",
        "try",
        "tl",
        "usd",
        "eur",
        "gbp",
        "chf",
        "cari",
        "hesabi",
        "hesap",
        "alacaklar",
        "saticilar",
        "alicilar",
        "iban",
        "merkez",
        "nezdindeki",
        "giden",
        "gelen",
        "transfer",
        "tarafina",
        "hesabina",
        "hesabindan",
        "av",
        "dr",
        "smmm",
        "ymm",
    }
)

TURKISH_ABBR_EXPANSIONS: dict[str, str] = {
    "ins": "insaat",
    "nak": "nakliye",
    "nakl": "nakliye",
    "nakliyat": "nakliye",
    "tas": "tasiyicilar",
    "turz": "turizm",
    "tur": "turizm",
    "gid": "gida",
    "taah": "taahhut",
    "oto": "otomotiv",
    "loj": "lojistik",
    "tek": "teknoloji",
    "elek": "elektrik",
    "koop": "kooperatifi",
    "san": "sanayi",
    "tic": "ticaret",
}

# Tek doğruluk kaynağı: en üst öncelikli evrensel gürültü temizleme kalıpları
UNIVERSAL_DATE_RE = re.compile(
    r"\b\d{1,2}[./-]\d{1,2}[./-]\d{2,4}(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?\b"
    r"|\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b",
    re.IGNORECASE,
)
UNIVERSAL_REF_NO_RE = re.compile(
    r"(?:sorgu|referans|ref|fi[şs]|m[üu][şs]teri|dekont|i[şs]lem|s[öo]zle[şs]me\s+hesap|hesap)\s*"
    r"(?:no['’]?lu|nolu|numaras[ıi]|numaral[ıi]|no)\s*[:=]?\s*[a-zA-Z0-9\-/]*"
    r"|\b(?:g[öo]nd\.?\s*)?bank\.?\s*kodu\s*[:=]\s*\d+"
    r"|\bm[üu][şs]teri-ekno\s*:?\s*[\d\-]*"
    r"|\b(?:amir|amr|lehdar|lhd|a[çc][ıi]klama|aciklama)\s*[:=]"
    r"|\b\d{4}-\d{5,8}\b\.?"
    r"|\b(?:i[şsŞS]cep|iscep)\b\.?"
    r"|\bvdkod\s*[:=]?\s*[a-zA-Z0-9\-/]*"
    r"|\bkurum\s*kod(?:u)?\s*[:=]?\s*[a-zA-Z0-9\-/]*"
    r"|[\d.,]+\s*(?:TRY|TL|USD|EUR|GBP|CHF)\s*[ÜUüu][Zz]\.?"
    r"|\bH\d{10,}\b"
    r"|\bOD\*+"
    r"|\*{2,}"
    r"|\b\d[\d.,]*\s*tutar[ıiİI]nda\b"
    r"|\bson\s+[öoÖO]deme\s+tarihl[iıİI]\b"
    r"|\b(?:v\.?\s*d\.?|vergi\s+dairesi)\s*:?\s*[^.,;\-\r\n]+?"
    r"(?=\s*(?:v\.?\s*n\.?|vkn|tckn|sorgu|ref|tr\d|[.,;\-]|$))"
    r"|\b(?:v\.?\s*n\.?|vkn|tckn)\s*:?\s*\d{10,11}\b"
    r"|\b\d{6,}\s*(?:sorgu|referans|ref)\s*(?:no['’]?lu|nolu|numaral[ıi])\b"
    r"|\b(?:ad\s+soyad|son\s+[öo]deme\s+tarihi|son\s+tarihi|vade\s+tarihi)\s*:[^,|\r\n]*"
    r"|\bfatura\s+tutar[ıi]\s*:\s*[\d.,]+\s*(?:TL|TRY|USD|EUR|GBP|CHF)?"
    r"|\b[a-zA-Z]{2,5}20\d{2}\d{6,}(?:nolu)?\b"
    r"|\bft\.?\s*bed\.?\s*[öo]demesi\b"
    r"|\bfatura\s+bedeli\s+[öo]demesi\b",
    re.IGNORECASE,
)
UNIVERSAL_BRANCH_RE = re.compile(
    r"(?:^|[\s,.\-/])(?:[şs]ube(?:\s+ad[ıi])?|[şs]b\.?)\s*:\s*[^.,;\-\r\n]+?"
    r"(?=\s*(?:[.,;\-/]|v\.?\s*n\.?|v\.?\s*d\.?|sorgu|tr\d|nezdinde|$))"
    r"|\b[a-zA-ZçğıöşüÇĞİÖŞÜ0-9]+\s+(?:[şs]ubesi|subesi|[şs]b\.?)\b"
    r"|\b(?:subesi|[şs]ubesi|sube|[şs]ube)\b",
    re.IGNORECASE,
)
TOXIC_PHRASES_RE = re.compile(
    r"\bcari\s+hesab[ae]\s+mahsuben\b"
    r"|\bhesab[ae]\s+mahsuben\b"
    r"|\bcari\s+hesab[ae]\s+istinaden\b"
    r"|\bcari\s+hesap\s+mahsuben\b",
    re.IGNORECASE,
)
UNIVERSAL_FILLER_PHRASES_RE = re.compile(
    r"\bcari\s+hesab[ae]\s+mahsuben\b"
    r"|\bhesab[ae]\s+mahsuben\b"
    r"|\bcari\s+hesab[ae]\s+istinaden\b"
    r"|\bcari\s+hesap\s+mahsuben\b"
    r"|\banl[ıi]k\s+[öo]deme\b"
    r"|\bltd\.?\s*[şs]ti\.?\b"
    r"|\ba\.?\s*[şs]\.?(?=\s|$|[.,;\-)/])"
    r"|\bt[üu]rk[iıİI]ye(?:\s+cumhur[iıİI]yet[iıİI])?\b"
    r"|\bcumhur[iıİI]yet[iıİI]\b"
    r"|\bt\.\s*c\.?"
    r"|\b(?:hesab[ıiİI]ndan|hesab[ıiİI]na|taraf[ıiİI]ndan|taraf[ıiİI]na|aktar[ıiİI]lan|gelen|giden|yap[ıiİI]lan|"
    r"yap[ıiİI]lm[ıiİI][şsŞS]t[ıiİI]r|fast|eft|havale|transfer|[öoÖO]demesi|[öoÖO]deme|bedeli|bedel|"
    r"limited|anonim|[şsŞS]irketi|[şsŞS]irket|sanayi|ticaret|ithalat|ihracat|"
    r"san\.?|tic\.?|ith\.?|ihr\.?|ltd\.?|[şsŞS]ti\.?|tarihli|nolu|no['’]?lu|"
    r"iban|merkez|nezdindeki|nezdinde|ait|ve)\b",
    re.IGNORECASE,
)
# Kur (49,8219000) ve tutar (125000,00) parçalarına dokunmadan bağımsız 6+ haneli kodları siler
UNIVERSAL_NUMBER_RE = re.compile(r"(?<![.,\d])\b\d{6,}\b(?![.,]\d)")
INVOICE_NO_EXTRACT_RE = re.compile(
    r"(?:fatura\s*no|ft\.?\s*no)\s*:?\s*([A-Z0-9][A-Z0-9\-/]{4,})"
    r"|\b([A-Z]{2,5}20\d{2}\d{5,})(?:nolu)?\b"
    r"|\b(20\d{2}\d{5,})(?=\s+(?:nakliye|fatura|ft)\b)",
    re.IGNORECASE,
)
INVOICE_PHRASE_SHORTEN_RE = re.compile(
    r"\b(\d{1,6})\s*nolu\s*fatura(?:\s*[öoÖO]demesi)?\b",
    re.IGNORECASE,
)
STAR_SEPARATOR_RE = re.compile(r"(?<!\*)\*(?!\*)")
LLM_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+(?:\.[A-Za-z]{2,}|\s+(?:com|net|org|edu|gov|tr|io|co))\b",
    re.IGNORECASE,
)
LLM_TR_MOBILE_RE = re.compile(
    r"(?<!\d)(?:\+?90[\s\-]?)?0?5\d{2}[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}(?!\d)"
)


def mask_llm_pii(text: str) -> str:
    """LLM istemlerine giden metindeki e-posta ve TR cep telefonu numaralarını maskeler."""
    if not text:
        return ""
    masked = LLM_EMAIL_RE.sub("[EMAIL]", text)
    return LLM_TR_MOBILE_RE.sub("[TEL]", masked)


# text_safety.tr_upper ile tek kaynak üzerinden Türkçe büyük harf dönüşümü
upper_turkish = tr_upper


@lru_cache(maxsize=512)
def _own_core_phrase(own_company_name: str) -> tuple[str, ...]:
    if not own_company_name:
        return ()
    return tuple(
        tok
        for tok in _NON_ALNUM_SPACE_RE.sub(" ", fold_turkish(own_company_name)).split()
        if len(tok) >= 2 and not tok.isdigit() and tok not in LEGAL_SUFFIX_STOP_WORDS
    )


def _strip_own_company_phrase(text: str, own_company_name: str) -> str:
    """Kendi unvanı yalnızca bitişik öbek olarak siler; başka carilerin kelimesini korur."""
    own_core = _own_core_phrase(own_company_name)
    if len(own_core) < 2:
        return text
    raw_words = text.split()
    folded_words = [_NON_ALNUM_RE.sub("", fold_turkish(w)) for w in raw_words]
    kept: list[str] = []
    idx = 0
    span = len(own_core)
    while idx < len(raw_words):
        if idx + span <= len(raw_words) and tuple(folded_words[idx : idx + span]) == own_core:
            idx += span
            while idx < len(raw_words) and folded_words[idx] in LEGAL_SUFFIX_STOP_WORDS:
                idx += 1
            continue
        kept.append(raw_words[idx])
        idx += 1
    return " ".join(kept)


def extract_invoice_ref(text: str) -> str:
    """Açıklamadan fatura numarasını (`Fatura No:...` / `ABC20260000123`) koruyarak çıkarır."""
    if not text:
        return ""
    match = INVOICE_NO_EXTRACT_RE.search(text)
    if not match:
        return ""
    return (match.group(1) or match.group(2) or match.group(3) or "").strip()


def strip_counterpart_noise(text: str, *, own_company_name: str = "") -> str:
    """En üst öncelikli evrensel temizlik: tarih, ref/IBAN/VKN, kendi unvan, dolgu ve ekler."""
    inv_ref = extract_invoice_ref(text)
    cleaned = text or ""
    cleaned = IBAN_INLINE_RE.sub(" ", cleaned)
    cleaned = IBAN_RE.sub(" ", cleaned)
    cleaned = STAR_SEPARATOR_RE.sub(" ", cleaned)
    cleaned = UNIVERSAL_DATE_RE.sub(" ", cleaned)
    cleaned = UNIVERSAL_REF_NO_RE.sub(" ", cleaned)
    cleaned = UNIVERSAL_BRANCH_RE.sub(" ", cleaned)
    if own_company_name:
        cleaned = _strip_own_company_phrase(cleaned, own_company_name)
    cleaned = UNIVERSAL_NUMBER_RE.sub(" ", cleaned)
    cleaned = INVOICE_PHRASE_SHORTEN_RE.sub(r"F.\1", cleaned)
    cleaned = UNIVERSAL_FILLER_PHRASES_RE.sub(" ", cleaned)
    cleaned = _STANDALONE_DOT_RE.sub(" ", cleaned)
    result = strip_edge_punct(_MULTI_SPACE_RE.sub(" ", cleaned).strip(" |()"))
    if inv_ref and inv_ref.lower() not in result.lower():
        return f"{result} {inv_ref}".strip() if result else inv_ref
    return result


def expand_counterpart_tokens(text: str) -> list[str]:
    """Cari eşleştirmesi için Türkçe kısaltmaları genişletip sıralı ayırt edici token üretir."""
    if not text:
        return []
    cleaned = _NON_ALNUM_SPACE_RE.sub(" ", fold_turkish(text))
    tokens: list[str] = []
    for raw_tok in cleaned.split():
        if len(raw_tok) < 2 or raw_tok.isdigit():
            continue
        expanded = TURKISH_ABBR_EXPANSIONS.get(raw_tok, raw_tok)
        if expanded in COMPANY_STOP_WORDS:
            continue
        tokens.append(expanded)
    return tokens


def normalize_iban(raw: str) -> str:
    """IBAN veya maskeli IBAN metninden boşluk, satır sonu ve tireleri temizler."""
    return re.sub(r"[\s\r\n\-]+", "", raw or "").upper()


def extract_ibans(text: str) -> list[str]:
    """Metindeki tam Türk IBAN'larını normalize edilmiş halde döndürür."""
    if not text:
        return []
    return [normalize_iban(match.group(0)) for match in IBAN_COMPACT_RE.finditer(text)]


BRANCH_ACCOUNT_RE = re.compile(r"\b\d{3,5}-(\d{5,10})\b")
LONG_ACCOUNT_NO_RE = re.compile(r"\b(\d{7,16})\b")
MASKED_TAIL_RE = re.compile(r"\*+(\d{3,6})\b")


def extract_account_ref_suffixes(text: str) -> set[str]:
    """Tireli şube-hesap, uzun hesap no ve maskeli son hane kalıplarından 3-6 hane sonek üretir."""
    if not text:
        return set()
    suffixes: set[str] = set()
    for pattern in (BRANCH_ACCOUNT_RE, LONG_ACCOUNT_NO_RE):
        for raw in pattern.findall(text):
            for width in (6, 5, 4, 3):
                if len(raw) >= width:
                    suffixes.add(raw[-width:])
    for tail in MASKED_TAIL_RE.findall(text):
        suffixes.add(tail)
    return suffixes


@lru_cache(maxsize=512)
def extract_core_company_tokens(name: str) -> frozenset[str]:
    """Unvandaki hukuki ekleri (`A.Ş.`, `ANONİM ŞİRKETİ`, `LTD. ŞTİ.`) temizleyip token döndürür."""
    if not name:
        return frozenset()
    cleaned = _NON_ALNUM_SPACE_RE.sub(" ", fold_turkish(name))
    return frozenset(
        tok
        for tok in cleaned.split()
        if len(tok) >= 2 and not tok.isdigit() and tok not in LEGAL_SUFFIX_STOP_WORDS
    )


def extract_distinctive_tokens(text: str) -> set[str]:
    """Cari/açıklama eşleştirmesi için ayırt edici şirket ve kişi token'larını döndürür."""
    if not text:
        return set()
    cleaned = _NON_ALNUM_SPACE_RE.sub(" ", fold_turkish(text))
    return {
        tok
        for tok in cleaned.split()
        if len(tok) >= 2 and not tok.isdigit() and tok not in COMPANY_STOP_WORDS
    }


def tokens_match_fuzzy(a: str, b: str, *, min_len: int = 4, threshold: float = 0.80) -> bool:
    """`min_len`+ kelimelerde `threshold` veya 4 harfte tek-harf yazım farkını eşleştirir."""
    if a == b:
        return True
    if len(a) < min_len or len(b) < min_len:
        return False
    if len(a) == len(b) == 4 and sum(ca != cb for ca, cb in zip(a, b, strict=True)) == 1:
        return True
    return SequenceMatcher(None, a, b).ratio() >= threshold


def fuzzy_token_overlap(
    left: Iterable[str],
    right: Iterable[str],
    *,
    min_len: int = 4,
    threshold: float = 0.80,
) -> set[str]:
    """`left` içinden `right` ile tam veya tek-harf toleranslı eşleşen kelimeleri döndürür."""
    right_set = set(right)
    matched: set[str] = set()
    for tok in left:
        if tok in right_set or any(
            tokens_match_fuzzy(tok, other, min_len=min_len, threshold=threshold)
            for other in right_set
        ):
            matched.add(tok)
    return matched
