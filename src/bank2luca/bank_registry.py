"""2026 TCMB Ödeme Sistemleri Katılımcıları (70 banka) merkezi kayıt defteri."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from types import MappingProxyType

from bank2luca.assets import load_tcmb_banks_data
from bank2luca.normalization import normalize_iban
from bank2luca.tabular import fold_turkish

MULTI_SPACE_RE = re.compile(r"\s+")
_SEP_PUNCT_RE = re.compile(r"[\-_/.,]+")
_LEGAL_SUFFIX_RE = re.compile(r"\b(?:a\.?s\.?|t\.?a\.?o\.?|t\.?a\.?s\.?)\b")
# Türkçe karakterlere duyarsız harf sınıfı eşlemesi (aracı banka adı soyma için)
_TR_CHAR_CLASSES = MappingProxyType(
    {
        "c": "[cç]",
        "g": "[gğ]",
        "i": "[iıİI]",
        "o": "[oö]",
        "s": "[sş]",
        "u": "[uü]",
    }
)
# Çok kısa veya genel alt-kelimelerle çakışan takma adlar için özel tam-sözcük sınırı gerekir.
_OVERLAP_GUARD_KEYS = MappingProxyType(
    {
        "ziraat": ("ziraat katilim", "ziraat dinamik"),
        "vakifbank": ("vakif katilim",),
    }
)
_INTERMEDIARY_EXTRA_PATTERNS: tuple[str, ...] = (
    r"t[üu]rk[iıİI]ye\s+cumhur[iıİI]yet[iıİI]\s+z[iıİI]raat\s+bankas[ıiİI](?:\s*a\.?[şsŞS]\.?)?",
    r"t\.?\s*c\.?\s*z[iıİI]raat\s+bankas[ıiİI](?:\s*a\.?[şsŞS]\.?)?",
    r"t[üu]rk[iıİI]ye\s+cumhur[iıİI]yet[iıİI]",
    r"t\.?\s*o\.?\s*m\.?\s*kat[ıiİI]l[ıiİI]m(?:\s+bankas[ıiİI])?(?:\s*a\.?[şsŞS]\.?)?",
    r"enpara\.com",
)


@dataclass(frozen=True)
class BankInfo:
    """Tek bir TCMB ödeme sistemi katılımcı banka kaydı."""

    code: str
    key: str
    name: str
    aliases: tuple[str, ...]


@lru_cache(maxsize=1)
def _load_registry() -> tuple[tuple[BankInfo, ...], MappingProxyType[str, BankInfo]]:
    raw = load_tcmb_banks_data()
    banks: list[BankInfo] = []
    by_code: dict[str, BankInfo] = {}
    for item in raw.get("banks", []):
        code = str(item["code"]).strip().zfill(4)
        key = str(item["key"]).strip().lower()
        name = str(item["name"]).strip()
        raw_aliases = [str(a).strip() for a in item.get("aliases", []) if str(a).strip()]
        folded_aliases = tuple(dict.fromkeys(fold_turkish(a) for a in raw_aliases))
        info = BankInfo(code=code, key=key, name=name, aliases=folded_aliases)
        banks.append(info)
        by_code[code] = info
    return tuple(banks), MappingProxyType(by_code)


def list_tcmb_banks() -> tuple[BankInfo, ...]:
    """Kayıtlı tüm TCMB katılımcı bankalarını döndürür."""
    banks, _ = _load_registry()
    return banks


def lookup_bank_by_code(code: str | int) -> BankInfo | None:
    """EFT/TCMB banka kodundan (`"15"`, `"0015"`, `"0215"`, `"0216"` vb.) banka bulur."""
    raw = str(code).strip()
    digits = re.sub(r"\D+", "", raw)
    if not digits:
        return None
    norm_code = digits[-4:].zfill(4) if len(digits) > 4 else digits.zfill(4)
    _, by_code = _load_registry()
    return by_code.get(norm_code)


def lookup_bank_from_iban(iban: str) -> BankInfo | None:
    """Türk IBAN'ının 5–9. hanesindeki banka kodundan (`TRXX00015...`) banka bulur."""
    compact = normalize_iban(iban)
    if not compact.startswith("TR") or len(compact) < 9:
        return None
    bank_code_5 = compact[4:9]
    if not bank_code_5.isdigit():
        return None
    return lookup_bank_by_code(bank_code_5)


def _compile_alias_pattern(alias: str) -> re.Pattern[str]:
    pattern = r"(?<![a-z0-9])" + re.escape(alias).replace(r"\ ", r"\s+") + r"(?![a-z0-9])"
    return re.compile(pattern)


@lru_cache(maxsize=1)
def _compiled_bank_patterns() -> tuple[
    tuple[BankInfo, tuple[re.Pattern[str], ...], tuple[re.Pattern[str], ...]], ...
]:
    banks, _ = _load_registry()
    compiled_guard_by_alias: dict[str, re.Pattern[str]] = {}
    items: list[tuple[BankInfo, tuple[re.Pattern[str], ...], tuple[re.Pattern[str], ...]]] = []
    for info in banks:
        suppressed = _OVERLAP_GUARD_KEYS.get(info.key, ())
        guard_patterns = tuple(
            compiled_guard_by_alias.setdefault(p, _compile_alias_pattern(p)) for p in suppressed
        )
        alias_patterns = tuple(_compile_alias_pattern(alias) for alias in info.aliases if alias)
        items.append((info, guard_patterns, alias_patterns))
    return tuple(items)


def find_banks_in_text(text: str) -> list[BankInfo]:
    """Metinde geçen TCMB bankalarını eşleşen takma adlara göre (katılım öncelikli) döndürür."""
    if not text:
        return []
    folded = fold_turkish(_SEP_PUNCT_RE.sub(" ", text))
    if not folded:
        return []
    matched: list[BankInfo] = []
    for info, guard_patterns, alias_patterns in _compiled_bank_patterns():
        if guard_patterns and any(pat.search(folded) is not None for pat in guard_patterns):
            continue
        if any(pat.search(folded) is not None for pat in alias_patterns):
            matched.append(info)
    return matched


@lru_cache(maxsize=2048)
def _cached_bank_keys(text: str) -> frozenset[str]:
    return frozenset(info.key for info in find_banks_in_text(text))


def find_bank_keys_in_text(text: str) -> set[str]:
    """Metinde geçen banka anahtarlarını (`vakifbank`, `kuveyt`, `vakifkatilim` vb.) döndürür."""
    if not text:
        return set()
    return set(_cached_bank_keys(text))


def account_matches_bank_keys(account_text: str, bank_keys: set[str]) -> bool:
    """Hesap adı/kodu metninin verilen banka anahtarlarıyla eşleşip eşleşmediğini döndürür."""
    if not bank_keys:
        return False
    return bool(bank_keys & find_bank_keys_in_text(account_text))


def _folded_alias_to_tr_regex(alias: str) -> str:
    parts: list[str] = []
    for ch in alias:
        if ch == " ":
            parts.append(r"\s+")
        elif ch in _TR_CHAR_CLASSES:
            parts.append(_TR_CHAR_CLASSES[ch])
        else:
            parts.append(re.escape(ch))
    legal_tail = r"(?:\s*(?:t\.?\s*a\.?\s*o\.?|t\.?\s*a\.?\s*[şs]\.?|a\.?\s*[şs]\.?|s\.?\s*a\.?))?"
    return r"\b" + "".join(parts) + legal_tail


@lru_cache(maxsize=1)
def _intermediary_bank_regex() -> re.Pattern[str]:
    banks, _ = _load_registry()
    aliases: set[str] = set()
    for info in banks:
        folded_name = fold_turkish(_LEGAL_SUFFIX_RE.sub("", info.name))
        cleaned_name = MULTI_SPACE_RE.sub(" ", folded_name.replace(".", " ")).strip()
        if len(cleaned_name) >= 5:
            aliases.add(cleaned_name)
        for alias in info.aliases:
            # Çok kısa 2-3 harfli kısaltmalar ("vb", "q", "ing", "teb") sadeleştirme sırasında
            # şirket adlarına dokunmasın; en az 4 karakter veya çok kelimeli banka ifadeleri.
            if len(alias) >= 4 or " " in alias:
                aliases.add(alias)
    ordered = sorted(aliases, key=len, reverse=True)
    patterns = [*_INTERMEDIARY_EXTRA_PATTERNS, *(_folded_alias_to_tr_regex(a) for a in ordered)]
    return re.compile(r"(?:" + "|".join(patterns) + r")", re.IGNORECASE)


def strip_intermediary_bank_names(text: str) -> str:
    """Açıklama metnindeki aracı banka unvanlarını temizleyip boşlukları düzenler."""
    if not text:
        return ""
    cleaned = _intermediary_bank_regex().sub(" ", text)
    return MULTI_SPACE_RE.sub(" ", cleaned).strip()
