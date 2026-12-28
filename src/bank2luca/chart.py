"""Hesap planı / Luca Mizan yükleme, döviz tespiti, yaprak `102.*` ve FX cari eşleştirme."""

from __future__ import annotations

import json
import re
import zipfile
from collections.abc import Iterable
from pathlib import Path
from types import MappingProxyType
from typing import Any

from bank2luca.bank_registry import account_matches_bank_keys, find_bank_keys_in_text
from bank2luca.models import AccountInfo, MatchDecision
from bank2luca.normalization import (
    IBAN_INLINE_RE,
    MASKED_IBAN_RE,
    TRAILING_MASKED_IBAN_RE,
    expand_counterpart_tokens,
    normalize_iban,
    strip_counterpart_noise,
    upper_turkish,
)
from bank2luca.pdf_reader import read_pdf_first_page_text
from bank2luca.tabular import (
    find_header_row,
    fold_turkish,
    map_header_indices,
    read_tabular_rows,
)

ACCOUNT_CODE_RE = re.compile(r"^\d{3}(?:[.\-/][A-Za-z0-9çğıöşüÇĞİÖŞÜ_]+)*$")
DIGITS_RUN_RE = re.compile(r"\d{5,}")
DATE_ROW_RE = re.compile(r"\b\d{2}[./-]\d{2}[./-]\d{4}\b")
ACCOUNT_SUFFIX_TOKEN_RE = re.compile(r"(?<![A-ZÇĞİÖŞÜ0-9*])\d{3,6}(?![A-ZÇĞİÖŞÜ0-9])")
CLOSED_ACCOUNT_RE = re.compile(r"^(?:KAPALI|KPL)(?:[\s\-./:_]|$)")
LEADING_PUNCT_RE = re.compile(r"^[\s\-./:_()\[\]]+")
TABULAR_READ_ERRORS = (OSError, ValueError, KeyError, zipfile.BadZipFile)

STATEMENT_HEADER_GROUPS: tuple[tuple[str, ...], ...] = (
    ("tarih", "hareket tarih", "islem tarihi", "tarih saat", "date"),
    ("aciklama", "fis aciklama", "detay", "hareket", "description"),
    ("tutar", "islem tutari", "borc", "alacak", "bakiye", "amount", "balance"),
)

CHART_COLUMN_ALIASES: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        "code": ("hesap kodu", "hesap no", "kod", "account code", "account_code"),
        "name": ("hesap adi", "hesap ismi", "adi", "unvan", "aciklama", "account name", "ad"),
        "currency": ("doviz cinsi", "para birimi", "doviz", "pb", "currency", "ccy"),
    }
)

# Uzun ifadeler önce kontrol edilir; kelime sınırları substring yanlış pozitiflerini engeller.
CURRENCY_WORD_REGEXES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("USD", re.compile(r"(?<![A-ZÇĞİÖŞÜ0-9])(?:ABD\s+DOLARI|USD|DOLAR)(?![A-ZÇĞİÖŞÜ0-9])")),
    ("EUR", re.compile(r"(?<![A-ZÇĞİÖŞÜ0-9])(?:EUR|EURO|AVRO)(?![A-ZÇĞİÖŞÜ0-9])")),
    ("GBP", re.compile(r"(?<![A-ZÇĞİÖŞÜ0-9])(?:GBP|STERL[İI]N|POUND)(?![A-ZÇĞİÖŞÜ0-9])")),
    ("CHF", re.compile(r"(?<![A-ZÇĞİÖŞÜ0-9])(?:CHF|FRANK)(?![A-ZÇĞİÖŞÜ0-9])")),
    ("TRY", re.compile(r"(?<![A-ZÇĞİÖŞÜ0-9])(?:T[ÜU]RK\s+L[İI]RASI|TRY|TL)(?![A-ZÇĞİÖŞÜ0-9])")),
)

KNOWN_CURRENCIES = frozenset({"TRY", "USD", "EUR", "GBP", "CHF"})

COUNTERPART_PREFIXES = (
    "120",
    "131",
    "320",
    "331",
    "336",
    "335",
    "360",
    "361",
    "431",
    "195",
    "159",
    "340",
)


def is_closed_account(name: str) -> bool:
    """Baştaki boşluk/noktalama temizlenince `KAPALI`/`KPL` önekiyle başlıyorsa kapalı sayar."""
    cleaned = LEADING_PUNCT_RE.sub("", upper_turkish(name or ""))
    if not cleaned:
        return False
    return CLOSED_ACCOUNT_RE.match(cleaned) is not None


def _normalize_explicit_currency(raw: str) -> str | None:
    upper = upper_turkish(raw.strip())
    if not upper:
        return None
    if upper == "TL":
        return "TRY"
    if upper in KNOWN_CURRENCIES:
        return upper
    detected, explicit = detect_currency_with_flag(upper)
    return detected if explicit else None


def detect_currency_with_flag(text: str) -> tuple[str, bool]:
    """Türkçe uyumlu kelime sınırı eşleşmesiyle `(para_birimi, acik_etiket_mi)` döndürür."""
    upper = upper_turkish(text.replace("_", " ").replace("-", " "))
    for code, pattern in CURRENCY_WORD_REGEXES:
        if pattern.search(upper):
            return code, True
    return "TRY", False


def _strip_currency_words(text: str) -> str:
    upper = upper_turkish(text.replace("_", " ").replace("-", " "))
    for _, pattern in CURRENCY_WORD_REGEXES:
        upper = pattern.sub(" ", upper)
    return re.sub(r"[^A-ZÇĞİÖŞÜ0-9]+", " ", upper).strip()


def _parent_code_prefix(code: str) -> str:
    for sep in (".", "-", "/"):
        if sep in code:
            return code.rsplit(sep, 1)[0]
    return code[:3]


def _has_prefix_match(
    desc_tokens: set[str],
    hits: set[str],
    unmatched_acc: set[str],
    last_desc_tok: str,
) -> int:
    if len(hits) < 2 or not unmatched_acc:
        return 0
    if (
        len(last_desc_tok) >= 2
        and last_desc_tok not in hits
        and any(t.startswith(last_desc_tok) for t in unmatched_acc)
    ):
        return 1
    if any(
        len(dt) >= 5 and dt not in hits and any(t.startswith(dt) for t in unmatched_acc)
        for dt in desc_tokens
    ):
        return 1
    return 0


def _compute_parent_codes(codes: Iterable[str]) -> frozenset[str]:
    code_set = set(codes)
    parents: set[str] = set()
    for code in code_set:
        for idx, ch in enumerate(code):
            if ch in (".", "-", "/") and idx > 0:
                anc = code[:idx]
                if anc in code_set:
                    parents.add(anc)
    return frozenset(parents)


class ChartOfAccounts:
    """Hesap kodları dizini ve arama/doğrulama yardımcısı."""

    def __init__(self, accounts: Iterable[AccountInfo] = ()) -> None:
        self._accounts: dict[str, AccountInfo] = {}
        for acc in accounts:
            if acc.code:
                self._accounts[acc.code.strip()] = acc
        self._sorted_codes: tuple[str, ...] = tuple(sorted(self._accounts))
        self._parent_codes: frozenset[str] = _compute_parent_codes(self._sorted_codes)
        self._all_leaf_accounts: tuple[AccountInfo, ...] = tuple(
            self._accounts[c] for c in self._sorted_codes if c not in self._parent_codes
        )
        self._open_leaf_accounts: tuple[AccountInfo, ...] = tuple(
            acc for acc in self._all_leaf_accounts if not is_closed_account(acc.name)
        )
        self.closed_codes: frozenset[str] = frozenset(
            acc.code for acc in self._accounts.values() if is_closed_account(acc.name)
        )

    def __len__(self) -> int:
        return len(self._accounts)

    def __contains__(self, code: object) -> bool:
        return isinstance(code, str) and code.strip() in self._accounts

    def get(self, code: str) -> AccountInfo | None:
        """Hesap koduna göre bilgi döndürür."""
        return self._accounts.get(code.strip())

    def all_accounts(self) -> list[AccountInfo]:
        """Tüm hesapları kod sırasıyla döndürür."""
        return [self._accounts[k] for k in self._sorted_codes]

    def is_leaf_code(self, code: str) -> bool:
        """Verilen hesabın alt hesabı olmayan bir yaprak hesap olup olmadığını döndürür."""
        clean = code.strip()
        return bool(clean) and clean not in self._parent_codes

    def leaf_accounts(self, prefix: str = "", *, include_closed: bool = False) -> list[AccountInfo]:
        """Ara/grup (ve varsayılan olarak kapalı) hesapları hariç tutan yaprak liste."""
        source = self._all_leaf_accounts if include_closed else self._open_leaf_accounts
        if not prefix:
            return list(source)
        return [acc for acc in source if acc.code.startswith(prefix)]

    def account_currency(self, code: str) -> tuple[str, bool]:
        """Hesabın `(para_birimi, acik_etiket_mi)` bilgisini döndürür."""
        acc = self.get(code)
        if acc is None:
            return "TRY", False
        if acc.currency_explicit:
            return acc.currency.upper(), True
        detected, explicit = detect_currency_with_flag(acc.name)
        if explicit:
            return detected, True
        return (acc.currency.upper() or "TRY"), acc.currency.upper() not in ("", "TRY")

    def find_fx_sibling_account(self, code: str, currency: str) -> AccountInfo | None:
        """Aynı unvan/kök altında hedef döviz cinsini taşıyan kardeş cari alt hesabı bulur."""
        target_curr = currency.upper().strip()
        if not target_curr or target_curr == "TRY":
            return None
        base_acc = self.get(code)
        if base_acc is None:
            return None
        own_curr, own_explicit = self.account_currency(base_acc.code)
        if own_explicit and own_curr == target_curr:
            return base_acc

        base_name = _strip_currency_words(base_acc.name)
        parent = _parent_code_prefix(base_acc.code)
        kebir = base_acc.code[:3]
        candidates = self._fx_candidates(base_acc.code, target_curr, parent, kebir)
        for cand in candidates:
            if base_name and _strip_currency_words(cand.name) == base_name:
                return cand
        return None

    def _fx_candidates(
        self,
        base_code: str,
        target_curr: str,
        parent: str,
        kebir: str,
    ) -> list[AccountInfo]:
        same_parent: list[AccountInfo] = []
        same_kebir: list[AccountInfo] = []
        for acc in self.leaf_accounts(kebir):
            if acc.code == base_code:
                continue
            acc_curr, explicit = self.account_currency(acc.code)
            if not (explicit and acc_curr == target_curr):
                continue
            if _parent_code_prefix(acc.code) == parent:
                same_parent.append(acc)
            else:
                same_kebir.append(acc)
        return [*same_parent, *same_kebir]

    def is_valid_code(self, code: str) -> bool:
        """Kodun dolu olup olmadığını ve varsa hesap planında bulunduğunu kontrol eder."""
        clean = code.strip()
        if not clean:
            return False
        if not self._accounts:
            return bool(ACCOUNT_CODE_RE.match(clean))
        return clean in self._accounts

    def name_of(self, code: str) -> str:
        """Hesap kodunun adını döndürür; yoksa boş dize."""
        info = self.get(code)
        return info.name if info else ""

    def detect_account_bank_keys(self, code: str) -> set[str]:
        """Hesap kodu ve adından TCMB banka anahtarlarını (`find_bank_keys_in_text`) döndürür."""
        clean = code.strip()
        if not clean:
            return set()
        return find_bank_keys_in_text(f"{clean} {self.name_of(clean)}")

    def search(
        self,
        query: str,
        limit: int = 10,
        *,
        preferred_currency: str | None = None,
    ) -> list[AccountInfo]:
        """Kod veya ad üzerinden (varsa hedef dövize öncelik vererek) hesap adaylarını bulur."""
        folded_query = fold_turkish(query)
        target_curr = (preferred_currency or "").upper().strip()
        if not folded_query:
            return self.leaf_accounts()[:limit]
        raw_tokens = [tok for tok in folded_query.split() if len(tok) > 1]
        exp_tokens = set(expand_counterpart_tokens(strip_counterpart_noise(query)))
        scored: list[tuple[int, AccountInfo]] = []
        for acc in self.leaf_accounts():
            haystack = fold_turkish(f"{acc.code} {acc.name}")
            if folded_query in haystack:
                score = 100
            else:
                acc_exp = expand_counterpart_tokens(acc.name)
                acc_exp_set = set(acc_exp)
                exp_hits = exp_tokens & acc_exp_set
                score = len(exp_hits) * 15
                if acc_exp and len(acc_exp[0]) >= 4 and acc_exp[0] in exp_tokens:
                    score += 35
                if score == 0:
                    score = sum(10 for tok in raw_tokens if tok in haystack)
            if score == 0:
                continue
            if target_curr and target_curr != "TRY":
                acc_curr, explicit = self.account_currency(acc.code)
                if explicit and acc_curr == target_curr:
                    score += 50
            scored.append((score, acc))
        scored.sort(key=lambda pair: (-pair[0], pair[1].code))
        return [acc for _, acc in scored[:limit]]

    def match_counterpart(
        self,
        text: str,
        *,
        direction: str = "any",
        preferred_currency: str | None = None,
        own_company_name: str = "",
    ) -> MatchDecision | None:
        """Açık yaprak cari hesaplardan (`120.*`/`320.*` vb.) güvenli `CHART` eşleşmesi bulur."""
        cleaned = strip_counterpart_noise(text, own_company_name=own_company_name)
        ordered_tokens = expand_counterpart_tokens(cleaned)
        desc_tokens = set(ordered_tokens)
        if not desc_tokens:
            return None
        last_desc_tok = ordered_tokens[-1] if ordered_tokens else ""
        folded_raw = fold_turkish(text)
        is_bill_payment = any(
            kw in folded_raw
            for kw in ("fatura tahsilat", "fatura odeme", "fatura bedel", "fat tahs", "fat odeme")
        )
        target_curr = (preferred_currency or "TRY").upper().strip() or "TRY"
        scored = self._score_counterpart_candidates(
            desc_tokens,
            direction,
            target_curr,
            last_desc_tok=last_desc_tok,
            is_bill_payment=is_bill_payment,
        )
        if not scored:
            return None
        scored.sort(key=lambda item: (-item[0], item[1].code))
        top_score, top_acc, top_hits, top_needed = scored[0]
        if len(scored) >= 2 and scored[1][0] == top_score:
            return None
        ratio = top_hits / max(top_needed, 1)
        confidence = round(min(0.90, 0.72 + 0.16 * ratio), 2)
        return MatchDecision(
            account_code=top_acc.code,
            account_name=top_acc.name,
            source="chart",
            confidence=confidence,
            reason=f"Hesap planı eşleşmesi ({top_hits}/{top_needed} anahtar kelime)",
            review_required=confidence < 0.85,
        )

    def _lead_token_matches(self, lead_tok: str, desc_tokens: set[str]) -> bool:
        if lead_tok in desc_tokens:
            return True
        if len(lead_tok) < 4:
            return False
        return any(
            len(dt) >= 4 and (dt.startswith(lead_tok) or lead_tok.startswith(dt))
            for dt in desc_tokens
        )

    @staticmethod
    def _counterpart_qualifies(
        acc_ordered: list[str],
        acc_tokens: set[str],
        hits: set[str],
        hit_count: int,
        *,
        is_bill_payment: bool,
        utility_words: frozenset[str],
    ) -> tuple[bool, bool, bool]:
        needed = len(acc_tokens)
        lead_tok = acc_ordered[0]
        lead_two_match = len(acc_ordered) >= 2 and acc_ordered[0] in hits and acc_ordered[1] in hits
        full_match = hit_count == needed and (needed >= 2 or len(next(iter(hits))) >= 6)
        high_partial = needed >= 3 and hit_count >= 2 and (hit_count / needed) >= 0.75
        lead_brand_match = (
            needed >= 4
            and (len(lead_tok) >= 4 or lead_two_match)
            and lead_tok in hits
            and hit_count >= 3
            and (hit_count / needed) >= 0.50
        )
        bill_brand_match = (
            is_bill_payment
            and len(lead_tok) >= 6
            and lead_tok in hits
            and bool(acc_tokens & utility_words)
        )
        ok = full_match or high_partial or lead_brand_match or bill_brand_match
        return ok, full_match, bill_brand_match

    def _score_counterpart_candidates(
        self,
        desc_tokens: set[str],
        direction: str,
        target_curr: str,
        *,
        last_desc_tok: str = "",
        is_bill_payment: bool = False,
    ) -> list[tuple[int, AccountInfo, int, int]]:
        utility_words = frozenset(
            {"iletisim", "telekom", "enerji", "elektrik", "dogalgaz", "dagitim"}
        )
        scored: list[tuple[int, AccountInfo, int, int]] = []
        for acc in self.leaf_accounts():
            if not acc.code.startswith(COUNTERPART_PREFIXES):
                continue
            acc_ordered = expand_counterpart_tokens(acc.name)
            acc_tokens = set(acc_ordered)
            if not acc_tokens or not self._lead_token_matches(acc_ordered[0], desc_tokens):
                continue
            hits = desc_tokens & acc_tokens
            if not hits:
                continue
            prefix_hit = _has_prefix_match(desc_tokens, hits, acc_tokens - hits, last_desc_tok)
            hit_count = len(hits) + prefix_hit
            needed = len(acc_tokens)
            ok, full_match, bill_brand_match = self._counterpart_qualifies(
                acc_ordered,
                acc_tokens,
                hits,
                hit_count,
                is_bill_payment=is_bill_payment,
                utility_words=utility_words,
            )
            if not ok:
                continue
            score = (
                len(hits) * 25
                + prefix_hit * 15
                + (20 if full_match else 0)
                + (15 if acc_ordered[0] in hits else 0)
                + (15 if bill_brand_match else 0)
            )
            if (direction == "in" and acc.code.startswith("120")) or (
                direction == "out" and acc.code.startswith("320")
            ):
                score += 10
            acc_curr, explicit = self.account_currency(acc.code)
            if explicit:
                score += 30 if acc_curr == target_curr else (-30 if target_curr == "TRY" else 0)
            scored.append((score, acc, hit_count, needed))
        return scored

    def save_cache(self, path: Path) -> Path:
        """Hesap planını `accounts_cache.json` biçiminde kaydeder."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "count": len(self._accounts),
            "accounts": [acc.to_dict() for acc in self.all_accounts()],
        }
        tmp_path = path.with_suffix(f"{path.suffix}.tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(path)
        return path

    @classmethod
    def load_cache(cls, path: Path) -> ChartOfAccounts:
        """`accounts_cache.json` dosyasından hesap planı yükler."""
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("accounts", []) if isinstance(data, dict) else []
        accounts = [AccountInfo.from_dict(item) for item in items if isinstance(item, dict)]
        return cls(accounts)

    @classmethod
    def from_file(cls, path: Path) -> ChartOfAccounts:
        """Luca Mizan XLSX veya hesap planı CSV/XLSX dosyasından `ChartOfAccounts` oluşturur."""
        rows = read_tabular_rows(path)
        header_info = find_header_row(
            rows,
            [CHART_COLUMN_ALIASES["code"], CHART_COLUMN_ALIASES["name"]],
            min_matches=2,
            max_scan=30,
        )
        if header_info is None:
            return cls(_parse_headerless_rows(rows))
        header_idx, headers = header_info
        mapping = map_header_indices(headers, CHART_COLUMN_ALIASES)
        if "code" not in mapping:
            return cls()
        return cls(_extract_accounts(rows[header_idx + 1 :], mapping))


def _trim_pdf_header_text(first_text: str) -> str:
    """PDF ilk sayfasından yalnızca tablo başlığı öncesi üst bilgi satırlarını alır."""
    kept: list[str] = []
    for line in first_text.splitlines():
        folded = fold_turkish(line)
        if not folded:
            continue
        is_header_line = "tarih" in folded and any(
            tok in folded for tok in ("bakiye", "tutar", "aciklama")
        )
        if is_header_line or (DATE_ROW_RE.search(line) and re.search(r"\d+[.,]\d{2}", line)):
            break
        kept.append(line)
    return " ".join(kept)


def _extract_hint_sources(statement_path: Path) -> tuple[str, str]:
    """`(dosya_adi, tablo_oncesi_ust_bilgi)` çiftini hareket satırlarını dışlayarak döndürür."""
    stem_text = statement_path.stem
    if statement_path.suffix.lower() == ".pdf":
        first_text = read_pdf_first_page_text(statement_path)
        return stem_text, _trim_pdf_header_text(first_text) if first_text else ""
    try:
        rows = read_tabular_rows(statement_path)
    except TABULAR_READ_ERRORS:
        return stem_text, ""

    header_info = find_header_row(rows, STATEMENT_HEADER_GROUPS, min_matches=2, max_scan=30)
    if header_info is not None:
        header_idx, _ = header_info
        meta_rows = rows[:header_idx]
    else:
        meta_rows = []
        for row in rows[:10]:
            row_text = " ".join(str(cell) for cell in row if cell is not None)
            if DATE_ROW_RE.search(row_text) and re.search(r"\d+[.,]\d{2}", row_text):
                break
            meta_rows.append(row)

    header_parts = [str(cell) for row in meta_rows for cell in row if cell is not None]
    return stem_text, " ".join(header_parts)


def _extract_identifiers_from_text(blob: str) -> tuple[set[str], set[str], set[str]]:
    ibans: set[str] = set()
    masked_prefixes: set[str] = set()
    for match in IBAN_INLINE_RE.finditer(blob):
        compact = normalize_iban(match.group(0))
        if "*" in compact:
            lead = compact.split("*", 1)[0]
            if len(lead) >= 12:
                masked_prefixes.add(lead)
        else:
            ibans.add(compact)
    for m_lead in TRAILING_MASKED_IBAN_RE.finditer(normalize_iban(blob)):
        masked_prefixes.add(m_lead.group(1).upper())

    digit_tokens = {m.group(0) for m in DIGITS_RUN_RE.finditer(blob)}
    for iban in ibans:
        digit_tokens.add(iban[-10:])
        digit_tokens.add(iban[-8:])
    for lead in masked_prefixes:
        if len(lead) >= 12:
            digit_tokens.add(lead[-8:])
    return ibans, masked_prefixes, digit_tokens


def extract_statement_bank_hints(statement_path: Path) -> dict[str, Any]:
    """Ekstre adı ve yalnızca tablo-öncesi üst bilgisinden banka/IBAN/döviz ipucu çıkarır."""
    stem_text, header_text = _extract_hint_sources(statement_path)
    combined = f"{stem_text} {header_text}".strip()
    banks = find_bank_keys_in_text(combined)
    stem_ibans, stem_masked, stem_digits = _extract_identifiers_from_text(stem_text)
    header_ibans, header_masked, header_digits = _extract_identifiers_from_text(header_text)
    currency, currency_explicit = detect_currency_with_flag(combined)
    return {
        "banks": banks,
        "digits": stem_digits | header_digits,
        "ibans": stem_ibans | header_ibans,
        "masked_prefixes": stem_masked | header_masked,
        "stem_digits": stem_digits,
        "stem_ibans": stem_ibans,
        "stem_masked_prefixes": stem_masked,
        "header_digits": header_digits,
        "header_ibans": header_ibans,
        "header_masked_prefixes": header_masked,
        "currency": currency,
        "currency_explicit": currency_explicit,
    }


def account_matches_bank_tokens(account: AccountInfo, banks: set[str]) -> bool:
    """Hesabın verilen banka adı anahtarlarından biriyle eşleşip eşleşmediğini döndürür."""
    return account_matches_bank_keys(f"{account.name} {account.code}", banks)


def _masked_iban_score(account_name: str, hints: dict[str, Any]) -> int:
    ibans: set[str] = hints["ibans"]
    digits: set[str] = hints["digits"]
    masked_prefixes: set[str] = hints.get("masked_prefixes", set())
    acc_compact = normalize_iban(account_name)
    for lead in masked_prefixes:
        if lead in acc_compact:
            return 120
    best = 0
    for prefix_raw, suffix in MASKED_IBAN_RE.findall(account_name):
        prefix = prefix_raw.upper()
        if any(iban.startswith(prefix) and iban.endswith(suffix) for iban in ibans):
            return 120
        if not ibans and len(suffix) >= 3 and any(tok.endswith(suffix) for tok in digits):
            best = max(best, 100)
    return best


def _suffix_account_number_score(
    account: AccountInfo,
    hints: dict[str, Any],
    *,
    allow_short_suffix: bool = False,
) -> int:
    digits: set[str] = hints["digits"]
    if not digits:
        return 0
    acc_digits = re.sub(r"\D+", "", f"{account.code} {account.name}")
    for token in digits:
        if len(token) >= 6 and token in acc_digits:
            return 100
    for name_tok in ACCOUNT_SUFFIX_TOKEN_RE.findall(upper_turkish(account.name)):
        if len(name_tok) >= 4 and any(d.endswith(name_tok) for d in digits):
            return 100
        if (
            allow_short_suffix
            and len(name_tok) == 3
            and any(len(d) >= 8 and d.endswith(name_tok) for d in digits)
        ):
            return 100
    return 0


def _candidate_currency(account: AccountInfo) -> tuple[str, bool]:
    if account.currency_explicit:
        return account.currency.upper(), True
    detected, explicit = detect_currency_with_flag(account.name)
    if explicit:
        return detected, True
    return (account.currency.upper() or "TRY"), account.currency.upper() not in ("", "TRY")


def _score_bank_account_candidate(
    account: AccountInfo,
    hints: dict[str, Any],
) -> tuple[int, bool, bool, bool, bool]:
    bank_match = account_matches_bank_tokens(account, hints["banks"])
    acc_curr, acc_curr_explicit = _candidate_currency(account)
    stmt_curr = hints["currency"]
    stmt_curr_explicit = bool(hints.get("currency_explicit", False))
    currency_match = acc_curr == stmt_curr
    currency_conflict = stmt_curr_explicit and acc_curr != stmt_curr

    allow_short = bank_match or (stmt_curr_explicit and currency_match)
    stem_hints = {
        "ibans": hints.get("stem_ibans", set()),
        "digits": hints.get("stem_digits", set()),
        "masked_prefixes": hints.get("stem_masked_prefixes", set()),
    }
    header_hints = {
        "ibans": hints.get("header_ibans", set()),
        "digits": hints.get("header_digits", set()),
        "masked_prefixes": hints.get("header_masked_prefixes", set()),
    }
    stem_score = max(
        _masked_iban_score(account.name, stem_hints),
        _suffix_account_number_score(account, stem_hints, allow_short_suffix=allow_short),
    )
    header_score = max(
        _masked_iban_score(account.name, header_hints),
        _suffix_account_number_score(account, header_hints, allow_short_suffix=allow_short),
    )
    # Dosya adındaki kendi hesap numarası / IBAN her zaman üst bilgiden yüksek önceliklidir.
    digit_score = (stem_score + 100) if stem_score > 0 else header_score
    digit_match = digit_score > 0
    score = digit_score
    if bank_match:
        score += 30
    if currency_match:
        score += 20 if stmt_curr != "TRY" else 10
    elif currency_conflict or (stmt_curr != "TRY" and not acc_curr_explicit):
        score -= 25

    return score, digit_match, bank_match, currency_match, currency_conflict


def match_bank_by_iban(iban: str, chart: ChartOfAccounts) -> AccountInfo | None:
    """Tam IBAN'ı mizandaki açık `102.*` hesaplarının maskeli IBAN'larıyla eşleştirir."""
    norm_iban = normalize_iban(iban)
    if not norm_iban.startswith("TR") or len(norm_iban) < 20:
        return None
    hints = {
        "banks": set(),
        "digits": {norm_iban[-10:], norm_iban[-8:]},
        "ibans": {norm_iban},
        "currency": "TRY",
        "currency_explicit": False,
    }
    matches: list[AccountInfo] = []
    for acc in chart.leaf_accounts("102"):
        if _masked_iban_score(acc.name, hints) >= 120:
            matches.append(acc)
    if len(matches) == 1:
        return matches[0]
    return None


def _is_generic_bank_only_key(cache_key: str) -> bool:
    if not cache_key.startswith("stem:"):
        return False
    stem_val = cache_key[5:].strip()
    bank_keys = find_bank_keys_in_text(stem_val)
    if not bank_keys:
        return False
    # Sadece banka adı (veya jenerik ekstre kelimeleri) taşıyorsa önbellekten alma.
    cleaned = re.sub(r"[\d_\-. ]+", " ", stem_val).strip()
    generic_words = {
        "ekstre",
        "ekstresi",
        "hesap",
        "hareket",
        "hareketleri",
        "ozet",
        "ozeti",
        "tl",
        "try",
        "usd",
        "eur",
        "gbp",
    }
    tokens = {tok for tok in cleaned.split() if tok not in generic_words}
    return len(tokens) <= 1


def extract_statement_bank_cache_key(
    statement_path: Path,
    *,
    hints: dict[str, Any] | None = None,
) -> str:
    """Kalıcı `102.*` öğrenimi için spesifik hesap/IBAN anahtarı üretir."""
    active_hints = hints if hints is not None else extract_statement_bank_hints(statement_path)
    if active_hints["stem_ibans"]:
        return f"iban:{sorted(active_hints['stem_ibans'])[0]}"
    if active_hints["stem_masked_prefixes"]:
        return f"masked:{sorted(active_hints['stem_masked_prefixes'])[0]}"
    stem_long = sorted(
        (d for d in active_hints["stem_digits"] if len(d) >= 8), key=len, reverse=True
    )
    if stem_long:
        return f"acct:{stem_long[0]}"
    if active_hints["header_ibans"]:
        return f"iban:{sorted(active_hints['header_ibans'])[0]}"
    if active_hints["header_masked_prefixes"]:
        return f"masked:{sorted(active_hints['header_masked_prefixes'])[0]}"
    header_long = sorted(
        (d for d in active_hints["header_digits"] if len(d) >= 8), key=len, reverse=True
    )
    if header_long:
        return f"acct:{header_long[0]}"
    return f"stem:{fold_turkish(statement_path.stem)}"


def match_bank_account_candidates(
    statement_path: Path,
    chart: ChartOfAccounts,
    *,
    learned_bank_map: dict[str, str] | None = None,
    hints: dict[str, Any] | None = None,
) -> tuple[AccountInfo | None, list[AccountInfo]]:
    """Ekstreyi döviz uyumunu gözeterek `102.*` yaprak hesaplarıyla eşleştirir.

    - Önce kalıcı `learned_bank_map` içindeki spesifik hesap/IBAN kaydını kontrol eder.
    - Jenerik banka adı anahtarı üzerinden başka alt hesaba asla taşımaz.
    - Açık döviz çelişkisinde (hesap no eşleşse bile) otomatik seçmez.
    - Tekil hesap/IBAN rakam eşleşmesinde otomatik seçer.
    - Banka adı eşleşip o bankanın aynı dövizde tek uygun adayı varsa otomatik seçer.
    """
    candidates = chart.leaf_accounts("102")
    if not candidates:
        return None, []
    cand_by_code = {acc.code: acc for acc in candidates}
    active_hints = hints if hints is not None else extract_statement_bank_hints(statement_path)
    if learned_bank_map:
        cache_key = extract_statement_bank_cache_key(statement_path, hints=active_hints)
        if not _is_generic_bank_only_key(cache_key):
            learned_code = learned_bank_map.get(cache_key)
            if learned_code and learned_code in cand_by_code:
                return cand_by_code[learned_code], candidates
    scored = sorted(
        ((*_score_bank_account_candidate(acc, active_hints), acc) for acc in candidates),
        key=lambda item: (-item[0], item[5].code),
    )
    ranked = [item[5] for item in scored]
    top_score, top_digit, top_bank, top_curr_ok, top_conflict, top_acc = scored[0]

    # Hesap no eşleşse bile açık döviz çelişkisinde otomatik seçme -> menüye düş.
    if top_digit and top_conflict:
        return None, ranked

    if top_digit and (len(scored) == 1 or top_score > scored[1][0]):
        return top_acc, ranked

    if top_bank and top_curr_ok and not top_conflict:
        same_bank_curr = [item for item in scored if item[2] and item[3] and not item[4]]
        if len(same_bank_curr) == 1:
            return top_acc, ranked

    return None, ranked


def _extract_accounts(
    data_rows: list[list[Any]],
    mapping: dict[str, int],
) -> list[AccountInfo]:
    code_idx = mapping["code"]
    name_idx = mapping.get("name")
    curr_idx = mapping.get("currency")
    accounts: list[AccountInfo] = []
    for row in data_rows:
        if code_idx >= len(row) or row[code_idx] is None:
            continue
        code = str(row[code_idx]).strip()
        if not ACCOUNT_CODE_RE.match(code):
            continue
        name = (
            str(row[name_idx]).strip()
            if name_idx is not None and name_idx < len(row) and row[name_idx] is not None
            else ""
        )
        raw_currency = (
            str(row[curr_idx]).strip()
            if curr_idx is not None and curr_idx < len(row) and row[curr_idx] is not None
            else ""
        )
        explicit_curr = _normalize_explicit_currency(raw_currency) if raw_currency else None
        if explicit_curr is not None:
            currency, is_explicit = explicit_curr, True
        else:
            currency, is_explicit = detect_currency_with_flag(name)
        accounts.append(
            AccountInfo(
                code=code,
                name=name,
                currency=currency,
                currency_explicit=is_explicit,
            )
        )
    return accounts


def _parse_headerless_rows(rows: list[list[Any]]) -> list[AccountInfo]:
    accounts: list[AccountInfo] = []
    for row in rows:
        if len(row) < 2 or row[0] is None:
            continue
        code = str(row[0]).strip()
        if not ACCOUNT_CODE_RE.match(code):
            continue
        name = str(row[1]).strip() if row[1] is not None else ""
        currency, is_explicit = detect_currency_with_flag(name)
        accounts.append(
            AccountInfo(code=code, name=name, currency=currency, currency_explicit=is_explicit)
        )
    return accounts
