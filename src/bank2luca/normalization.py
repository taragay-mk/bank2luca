"""Ortak Türkçe metin, şirket unvanı ve IBAN normalizasyon yardımcıları."""

from __future__ import annotations

import re

from bank2luca.tabular import fold_turkish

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
    }
)

TOXIC_PHRASES_RE = re.compile(
    r"\bcari\s+hesab[ae]\s+mahsuben\b"
    r"|\bcari\s+hesap\s+mahsuben\b"
    r"|\bcari\s+hesab[ae]\s+istinaden\b"
    r"|\bhesaba\s+mahsuben\b",
    re.IGNORECASE,
)
COUNTERPART_NOISE_RE = re.compile(
    r"\bt[üu]rkiye\s+cumhuriyeti\b"
    r"|\bt\.\s*c\.?"
    r"|\b[a-zA-Z]{2,5}20\d{2}\d{6,}(?:nolu)?\b"
    r"|\bft\.?\s*bed\.?\s*[öo]demesi\b"
    r"|\bfatura\s+bedeli\s+[öo]demesi\b"
    r"|\bnolu\b",
    re.IGNORECASE,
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


def _strip_own_company_phrase(text: str, own_company_name: str) -> str:
    """Kendi unvanı yalnızca bitişik öbek olarak siler; başka carilerin kelimesini korur."""
    own_core = [
        tok
        for tok in re.sub(r"[^a-z0-9 ]+", " ", fold_turkish(own_company_name)).split()
        if len(tok) >= 2 and not tok.isdigit() and tok not in LEGAL_SUFFIX_STOP_WORDS
    ]
    if not own_core:
        return text
    raw_words = text.split()
    folded_words = [re.sub(r"[^a-z0-9]+", "", fold_turkish(w)) for w in raw_words]
    kept: list[str] = []
    idx = 0
    span = len(own_core)
    while idx < len(raw_words):
        if idx + span <= len(raw_words) and folded_words[idx : idx + span] == own_core:
            idx += span
            while idx < len(raw_words) and folded_words[idx] in LEGAL_SUFFIX_STOP_WORDS:
                idx += 1
            continue
        kept.append(raw_words[idx])
        idx += 1
    return " ".join(kept)


def strip_counterpart_noise(text: str, *, own_company_name: str = "") -> str:
    """Cari karşılaştırması öncesi `T.C.`, e-Fatura no, `mahsuben` ve bitişik unvanı soyar."""
    cleaned = TOXIC_PHRASES_RE.sub(" ", text or "")
    cleaned = COUNTERPART_NOISE_RE.sub(" ", cleaned)
    if own_company_name:
        cleaned = _strip_own_company_phrase(cleaned, own_company_name)
    return re.sub(r"\s+", " ", cleaned).strip()


def expand_counterpart_tokens(text: str) -> list[str]:
    """Cari eşleştirmesi için Türkçe kısaltmaları genişletip sıralı ayırt edici token üretir."""
    if not text:
        return []
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", fold_turkish(text))
    tokens: list[str] = []
    for raw_tok in cleaned.split():
        if len(raw_tok) < 2 or raw_tok.isdigit():
            continue
        expanded = TURKISH_ABBR_EXPANSIONS.get(raw_tok, raw_tok)
        if expanded in COMPANY_STOP_WORDS:
            continue
        tokens.append(expanded)
    return tokens


def upper_turkish(text: str) -> str:
    """Türkçe `i -> İ`, `ı -> I` kurallarına uygun büyük harf dönüşümü."""
    return text.replace("i", "İ").replace("ı", "I").upper()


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


def extract_core_company_tokens(name: str) -> frozenset[str]:
    """Unvandaki hukuki ekleri (`A.Ş.`, `ANONİM ŞİRKETİ`, `LTD. ŞTİ.`) temizleyip token döndürür."""
    if not name:
        return frozenset()
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", fold_turkish(name))
    return frozenset(
        tok
        for tok in cleaned.split()
        if len(tok) >= 2 and not tok.isdigit() and tok not in LEGAL_SUFFIX_STOP_WORDS
    )


def extract_distinctive_tokens(text: str) -> set[str]:
    """Cari/açıklama eşleştirmesi için ayırt edici şirket ve kişi token'larını döndürür."""
    if not text:
        return set()
    cleaned = re.sub(r"[^a-z0-9 ]+", " ", fold_turkish(text))
    return {
        tok
        for tok in cleaned.split()
        if len(tok) >= 2 and not tok.isdigit() and tok not in COMPANY_STOP_WORDS
    }
