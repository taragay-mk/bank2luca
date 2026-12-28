"""Banka-bağımsız 193/642/335/108/770 açık yaprak hesap seçicileri ve AKPOS yardımcıları."""

from __future__ import annotations

import re
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from functools import lru_cache

from bank2luca.bank_registry import account_matches_bank_keys, find_bank_keys_in_text
from bank2luca.chart import ChartOfAccounts, is_closed_account
from bank2luca.memory import MemoryStore
from bank2luca.models import TWO_DP, AccountInfo, StatementRow
from bank2luca.tabular import fold_turkish

AKPOS_KS_RE = re.compile(r"\bKS\s*:\s*([0-9][0-9.,]*)\s*(?:TL|TRY)?\b", re.IGNORECASE)
_UCRET_WORD_RE = re.compile(r"\bucret(?:i|leri|ler)?\b")


FORBIDDEN_770_PERSONNEL_WORDS = (
    "brut",
    "maas",
    "personel",
    "isci",
    "sgk",
    "kidem",
    "ihbar",
    "yemek",
    "yol",
)


BANK_FEE_770_WORDS = ("banka", "komisyon", "masraf", "havale", "eft", "pos", "bsmv")


def is_forbidden_personnel_770(name: str) -> bool:
    """`770.*` hesabının personel/brüt ücret gideri olup olmadığını tespit eder."""
    folded = fold_turkish(name or "")
    if any(word in folded for word in FORBIDDEN_770_PERSONNEL_WORDS):
        return True
    has_ucret = _UCRET_WORD_RE.search(folded) is not None
    has_bank_word = any(word in folded for word in BANK_FEE_770_WORDS)
    return has_ucret and not has_bank_word


def find_unique_leaf(
    chart: ChartOfAccounts,
    prefix: str,
    predicate,
) -> AccountInfo | None:
    matches = [acc for acc in chart.leaf_accounts(prefix) if predicate(acc)]
    return matches[0] if len(matches) == 1 else None


_PAYROLL_EXCLUDE_WORDS = (
    "avans",
    "huzur",
    "bes",
    "emeklilik",
    "ihbar",
    "kidem",
    "tazminat",
    "ikramiye",
    "nafaka",
    "icra",
)


_PAYROLL_SUBTYPE_WORDS: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("avans",), ("avans",)),
    (("huzur",), ("huzur",)),
    (("bes", "bireysel emeklilik"), ("bes", "emeklilik")),
    (("ihbar",), ("ihbar",)),
    (("kidem",), ("kidem",)),
)


def _pick_most_frequent_from_memory(
    memory: MemoryStore | None,
    allowed_codes: set[str],
    keywords: tuple[str, ...],
) -> str | None:
    if memory is None or not allowed_codes:
        return None
    counts: dict[str, int] = {}
    for key, entry in memory.mappings.items():
        if not any(kw in key for kw in keywords):
            continue
        code = str(entry.get("account_code", "")).strip()
        if code in allowed_codes:
            counts[code] = counts.get(code, 0) + 1
    if not counts:
        return None
    top_count = max(counts.values())
    leaders = [code for code, cnt in counts.items() if cnt == top_count]
    return leaders[0] if len(leaders) == 1 else None


def _pick_bank_scoped_leaf(
    chart: ChartOfAccounts,
    prefix: str,
    preferred_words: tuple[str, ...],
    *,
    bank_account_code: str = "",
    description_text: str = "",
    memory: MemoryStore | None = None,
    memory_keywords: tuple[str, ...] = (),
    exclude_substrings: tuple[str, ...] = (),
    tie_break_word: str = "",
) -> AccountInfo | None:
    """Açık alt hesapları önce `exclude_substrings`, sonra aktif 102/metin/hafıza ile seçer.

    `exclude_substrings` tüm alt hesapları elerse geriye kalan `leaves` havuzuna geri düşer.
    """
    leaves = chart.leaf_accounts(prefix)
    if not leaves:
        return None

    filtered = (
        [a for a in leaves if not any(ex in fold_turkish(a.name) for ex in exclude_substrings)]
        if exclude_substrings
        else leaves
    )
    base = filtered or leaves
    if len(base) == 1:
        return base[0]
    pool = [a for a in base if any(w in fold_turkish(a.name) for w in preferred_words)] or base

    for bank_keys in (
        chart.detect_account_bank_keys(bank_account_code) if bank_account_code else set(),
        find_bank_keys_in_text(description_text),
    ):
        if not bank_keys:
            continue
        by_bank = [a for a in pool if account_matches_bank_keys(f"{a.code} {a.name}", bank_keys)]
        if len(by_bank) == 1:
            return by_bank[0]
        if tie_break_word and by_bank:
            narrowed = [a for a in by_bank if tie_break_word in fold_turkish(a.name)]
            if len(narrowed) == 1:
                return narrowed[0]

    mem_code = _pick_most_frequent_from_memory(
        memory,
        {a.code for a in pool},
        memory_keywords,
    )
    if mem_code is not None:
        return chart.get(mem_code)
    return pool[0] if len(pool) == 1 else None


def pick_withholding_193_account(
    chart: ChartOfAccounts,
    *,
    bank_account_code: str = "",
    description_text: str = "",
    memory: MemoryStore | None = None,
) -> AccountInfo | None:
    """Açık `193.*` stopaj hesabını önce banka anahtarıyla, sonra metin/hafızayla seçer."""
    return _pick_bank_scoped_leaf(
        chart,
        "193",
        ("stopaj", "mevduat", "faiz", "vergi", "pesin"),
        bank_account_code=bank_account_code,
        description_text=description_text,
        memory=memory,
        memory_keywords=("stopaj", "mevduat", "temdit", "faiz"),
        exclude_substrings=("gecici vergi",),
        tie_break_word="stopaj",
    )


def pick_interest_income_642_account(
    chart: ChartOfAccounts,
    *,
    bank_account_code: str = "",
    description_text: str = "",
    memory: MemoryStore | None = None,
) -> AccountInfo | None:
    """Açık `642.*` faiz geliri hesabını önce banka anahtarıyla, sonra metin/hafızayla seçer."""
    return _pick_bank_scoped_leaf(
        chart,
        "642",
        ("faiz", "mevduat", "temdit", "repo"),
        bank_account_code=bank_account_code,
        description_text=description_text,
        memory=memory,
        memory_keywords=("faiz", "mevduat", "temdit", "repo"),
        tie_break_word="faiz",
    )


@lru_cache(maxsize=256)
def _word_boundary_re(word: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])")


def _word_present(word: str, folded: str) -> bool:
    return _word_boundary_re(word).search(folded) is not None


def _pick_salary_candidate_pool(leaves: list[AccountInfo], folded: str) -> list[AccountInfo]:
    for trigger_words, target_words in _PAYROLL_SUBTYPE_WORDS:
        if any(_word_present(tw, folded) for tw in trigger_words):
            hits = [
                a
                for a in leaves
                if any(_word_present(w, fold_turkish(a.name)) for w in target_words)
            ]
            if hits:
                return hits
    general = [
        a
        for a in leaves
        if not any(_word_present(ex, fold_turkish(a.name)) for ex in _PAYROLL_EXCLUDE_WORDS)
    ]
    if not general:
        return leaves
    by_salary_word = [
        a for a in general if any(w in fold_turkish(a.name) for w in ("ucret", "maas"))
    ]
    if by_salary_word:
        return by_salary_word
    by_personnel = [a for a in general if "personel" in fold_turkish(a.name)]
    return by_personnel or general


def pick_payroll_335_account(
    chart: ChartOfAccounts,
    *,
    description_text: str = "",
    memory: MemoryStore | None = None,
) -> tuple[AccountInfo | None, bool, str]:
    """Açık `335.*` maaş/avans hesabını alt tür filtresi ve hafıza önceliğiyle seçer."""
    leaves = chart.leaf_accounts("335")
    if not leaves:
        return None, True, ""
    if len(leaves) == 1:
        return leaves[0], False, ""

    folded = fold_turkish(description_text)
    pool = _pick_salary_candidate_pool(leaves, folded)
    if len(pool) == 1:
        return pool[0], False, ""

    candidate_codes = {a.code for a in pool}
    mem_code = _pick_most_frequent_from_memory(
        memory,
        candidate_codes,
        ("maas", "ucret", "bordro", "personel", "avans"),
    )
    chosen = chart.get(mem_code) if mem_code is not None else None
    if chosen is None:
        chosen = sorted(pool, key=lambda a: (len(a.name), a.code))[0]
    others = ", ".join(a.code for a in pool if a.code != chosen.code)
    note = f"Birden fazla 335.* adayı var (diğerleri: {others})"
    return chosen, True, note


def pick_fallback_fee_account(chart: ChartOfAccounts) -> AccountInfo | None:
    """Açık banka masrafı alt hesabı yoksa personel-dışı genel `770.*` veya `780.*` seçer."""
    general_words = ("genel gider", "cesitli gider", "diger gider", "isletme gider", "finansman")
    non_personnel_770 = [
        a for a in chart.leaf_accounts("770") if not is_forbidden_personnel_770(a.name)
    ]
    gen_770 = [
        a for a in non_personnel_770 if any(w in fold_turkish(a.name) for w in general_words)
    ]
    if len(gen_770) == 1:
        return gen_770[0]
    if len(non_personnel_770) == 1:
        return non_personnel_770[0]
    leaf_780 = chart.leaf_accounts("780")
    return leaf_780[0] if len(leaf_780) == 1 else None


def parse_ks_amount(raw: str) -> Decimal | None:
    """`KS:7.96TL`, `KS:1,234.56` veya `KS:1.234,56` tutarını `Decimal` olarak ayrıştırır."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            normalized = cleaned.replace(".", "").replace(",", ".")
        else:
            normalized = cleaned.replace(",", "")
    elif "," in cleaned:
        normalized = cleaned.replace(",", ".")
    else:
        normalized = cleaned
    try:
        value = Decimal(normalized).quantize(TWO_DP, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    return value if value > 0 else None


def extract_akpos_ks_amount(text: str) -> Decimal | None:
    """Açıklama içindeki `KS:X.XXTL` komisyon tutarını döndürür."""
    match = AKPOS_KS_RE.search(text or "")
    if not match:
        return None
    return parse_ks_amount(match.group(1))


def is_akpos_row(row: StatementRow, profile_name: str = "") -> bool:
    """Satırın Akbank/Akpos POS giriş hareketi olup olmadığını belirler."""
    if row.direction != "in":
        return False
    if profile_name == "akpos_csv":
        return True
    folded = fold_turkish(f"{row.description} {row.sanitized_description}")
    return "akpos" in folded


def _pick_from_memory(
    memory: MemoryStore,
    chart: ChartOfAccounts,
    prefix: str,
) -> str | None:
    counts: dict[str, int] = {}
    for key, entry in memory.mappings.items():
        if "akpos" not in key:
            continue
        code = str(entry.get("account_code", "")).strip()
        if not code.startswith(prefix):
            continue
        if len(chart) > 0 and (code in chart and is_closed_account(chart.name_of(code))):
            continue
        counts[code] = counts.get(code, 0) + 1
    if not counts:
        return None
    return max(counts, key=lambda c: counts[c])


_POS_KEYWORDS = ("pos", "kredi karti")
_POS_MEMORY_KEYWORDS = ("pos", "akpos", "batch", "kredi karti")
_POS_MAINT_ACCOUNT_KEYWORDS = ("okc", "pos bakim", "pos yazilim", "donanim bakim")


def _narrow_pos_by_bank_keys(
    leaf_108: list[AccountInfo],
    bank_keys: set[str],
) -> AccountInfo | None:
    if not bank_keys:
        return None
    by_bank = [a for a in leaf_108 if account_matches_bank_keys(f"{a.code} {a.name}", bank_keys)]
    if not by_bank:
        return None
    preferred = [a for a in by_bank if any(w in fold_turkish(a.name) for w in _POS_KEYWORDS)]
    if len(preferred) == 1:
        return preferred[0]
    return by_bank[0] if len(by_bank) == 1 else None


def pick_pos_108_from_chart(
    chart: ChartOfAccounts,
    *,
    bank_account_code: str = "",
    description_text: str = "",
    memory: MemoryStore | None = None,
) -> str | None:
    """Açık `108.*` POS hesabını aktif 102 bankası → açıklama → hafıza → tekil sırasıyla seçer."""
    leaf_108 = chart.leaf_accounts("108")
    if not leaf_108:
        return None

    active_keys = chart.detect_account_bank_keys(bank_account_code) if bank_account_code else set()
    by_active = _narrow_pos_by_bank_keys(leaf_108, active_keys)
    if by_active is not None:
        return by_active.code

    desc_keys = find_bank_keys_in_text(description_text) if description_text else set()
    by_desc = _narrow_pos_by_bank_keys(leaf_108, desc_keys)
    if by_desc is not None:
        return by_desc.code

    pos_pool = [a for a in leaf_108 if any(w in fold_turkish(a.name) for w in _POS_KEYWORDS)]
    mem_pool = pos_pool or leaf_108
    mem_code = _pick_most_frequent_from_memory(
        memory,
        {a.code for a in mem_pool},
        _POS_MEMORY_KEYWORDS,
    )
    if mem_code is not None:
        return mem_code
    if len(pos_pool) == 1:
        return pos_pool[0].code
    return leaf_108[0].code if len(leaf_108) == 1 else None


def pick_pos_maintenance_account(
    chart: ChartOfAccounts,
    *,
    memory: MemoryStore | None = None,
) -> AccountInfo | None:
    """Açık `780.*`/`770.*` (personel-dışı) içinde ÖKC/POS bakım hesabını seçer."""
    candidates: list[AccountInfo] = []
    for prefix in ("780", "770"):
        for acc in chart.leaf_accounts(prefix):
            if prefix == "770" and is_forbidden_personnel_770(acc.name):
                continue
            folded_name = fold_turkish(acc.name)
            if any(kw in folded_name for kw in _POS_MAINT_ACCOUNT_KEYWORDS):
                candidates.append(acc)
    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        mem_code = _pick_most_frequent_from_memory(
            memory,
            {a.code for a in candidates},
            _POS_MAINT_ACCOUNT_KEYWORDS,
        )
        if mem_code is not None:
            return chart.get(mem_code)
    return None


def pick_comm_770_from_chart(chart: ChartOfAccounts) -> str | None:
    leaf_770 = [
        a
        for a in chart.leaf_accounts("770")
        if not is_forbidden_personnel_770(a.name)
        and any(w in fold_turkish(a.name) for w in BANK_FEE_770_WORDS)
    ]
    if not leaf_770:
        return None
    tier1 = [
        a for a in leaf_770 if "pos" in fold_turkish(a.name) and "komisyon" in fold_turkish(a.name)
    ]
    if len(tier1) == 1:
        return tier1[0].code
    tier2 = [
        a
        for a in leaf_770
        if "banka" in fold_turkish(a.name)
        and any(w in fold_turkish(a.name) for w in ("havale", "eft", "komisyon", "masraf"))
    ]
    if len(tier2) == 1:
        return tier2[0].code
    if len(leaf_770) == 1:
        return leaf_770[0].code
    return None


def resolve_akpos_accounts(
    memory: MemoryStore,
    chart: ChartOfAccounts,
    *,
    needs_commission: bool,
) -> tuple[str | None, str | None, list[str]]:
    """AKPOS için açık `108.*` ve `770.*` hesaplarını memory → chart sırasıyla çözer."""
    notes: list[str] = []
    pos_code = _pick_from_memory(memory, chart, "108")
    if pos_code is None and len(chart) > 0:
        pos_code = pick_pos_108_from_chart(chart, description_text="akpos akbank", memory=memory)
    if pos_code is None:
        notes.append("AKPOS 108.* POS hesabı bulunamadı — manuel kontrol gerekli")

    comm_code: str | None = None
    if needs_commission:
        comm_code = _pick_from_memory(memory, chart, "770")
        if comm_code is None and len(chart) > 0:
            comm_code = pick_comm_770_from_chart(chart)
        if comm_code is None:
            notes.append("AKPOS 770.* komisyon hesabı bulunamadı — manuel kontrol gerekli")
    return pos_code, comm_code, notes
