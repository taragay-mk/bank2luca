"""Güncel defter (Yevmiye / e-Defter / 102 Muavin) ön-filtre indeksi (`Counter` / multiset)."""

from __future__ import annotations

import re
import zipfile
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, Literal

from bank2luca.journal_learner import (
    YEVMIYE_ALIASES,
    parse_luca_voucher_banner,
    parse_luca_yevmiye_xlsx,
    read_edefter_xml,
    read_edefter_zip,
)
from bank2luca.models import (
    FX_TL_TOLERANCE,
    VIRMAN_DAY_TOLERANCE,
    JournalEntry,
    StatementRow,
    resolve_row_tl_amount,
)
from bank2luca.normalization import extract_distinctive_tokens, tokens_match_fuzzy
from bank2luca.tabular import (
    clean_reference,
    find_header_row,
    fold_turkish,
    map_header_indices,
    parse_date,
    parse_turkish_decimal,
    quantize_money,
    read_xlsx_all_sheets,
)

AMBIGUOUS_BOOKED_REASON = (
    "Aynı gün/tutarlı belirsiz eşleşme — 1 kayıt atlandı, çift kayıt kontrolü gerekli"
)
UNCERTAIN_PRIOR_OVERLAP_REASON = (
    "Defter ve önceki çıktı eşleştirilemedi (1 veya 2 işlem belirsiz) — "
    "banka ekstresi ile kontrol gerekli"
)
PRIOR_OUTPUT_BOOKED_REASON = "Önceki bank2luca çıktısında mevcut"


def _ambiguous_reason(suppressed_count: int) -> str:
    return (
        f"Aynı gün/tutarlı belirsiz eşleşme — "
        f"{suppressed_count} kayıt atlandı, çift kayıt kontrolü gerekli"
    )


SUMMARY_ROW_MARKERS = (
    "devir",
    "devreden",
    "genel toplam",
    "sayfa toplam",
    "donem toplami",
    "nakli yekun",
    "toplam:",
)
_SUMMARY_ANCHOR_RE = re.compile(
    r"^(?:devir\b|devreden\b|genel\s+toplam\b|sayfa\s+toplam\b|"
    r"donem\s+toplami\b|nakli\s+yekun\b|toplam\s*:)"
)

MUAVIN_ALIASES: MappingProxyType[str, tuple[str, ...]] = MappingProxyType(
    {
        **YEVMIYE_ALIASES,
        "entry_date": ("tarih", "fis tarihi", "yevmiye tarihi", "islem tarihi"),
        "entry_no": ("fis no", "evrak no", "yevmiye no", "madde no"),
    }
)
ACCOUNT_102_RE = re.compile(r"\b(102(?:[.\-/][A-Za-z0-9çğıöşüÇĞİÖŞÜ_]+)+)\b")


@dataclass(frozen=True)
class BookedEntry:
    """Defterde zaten kayıtlı tek bir `102.*` banka hareketi."""

    account_code: str
    entry_date: date
    direction: Literal["in", "out"]
    amount_tl: Decimal
    entry_no: str = ""
    source_file: str = ""
    description: str = ""
    counter_account_name: str = ""
    is_prior_output: bool = False
    evrak_no: str = ""


def _scoped_voucher_keys(entry: BookedEntry) -> tuple[tuple[str, date, str, Decimal, str], ...]:
    code = entry.account_code.strip()
    amt = quantize_money(abs(entry.amount_tl))
    keys: list[tuple[str, date, str, Decimal, str]] = []
    for raw in (entry.evrak_no, entry.entry_no):
        cleaned = raw.strip()
        if cleaned:
            keys.append((code, entry.entry_date, entry.direction, amt, cleaned))
    return tuple(keys)


def _entry_tokens(entry: BookedEntry) -> set[str]:
    entry_text = f"{entry.counter_account_name} {entry.description}".strip()
    return extract_distinctive_tokens(entry_text)


def _tokens_overlap(left: set[str], right: set[str]) -> bool:
    if not left or not right:
        return False
    return bool(left & right) or any(tokens_match_fuzzy(lt, rt) for lt in left for rt in right)


def _pair_by_predicate(
    auth_entries: Sequence[BookedEntry],
    prior_entries: Sequence[BookedEntry],
    used_auth: set[int],
    used_prior: set[int],
    auth_to_prior: dict[int, int],
    predicate: Any,
) -> None:
    for p_idx, prior in enumerate(prior_entries):
        if p_idx in used_prior:
            continue
        for a_idx, auth in enumerate(auth_entries):
            if a_idx in used_auth:
                continue
            if predicate(a_idx, auth, p_idx, prior):
                used_auth.add(a_idx)
                used_prior.add(p_idx)
                auth_to_prior[a_idx] = p_idx
                break


def _has_uncertain_unpaired_overlap(
    auth_toks: Sequence[set[str]],
    prior_toks: Sequence[set[str]],
    used_auth: set[int],
    used_prior: set[int],
) -> bool:
    unpaired_auth = [i for i in range(len(auth_toks)) if i not in used_auth]
    unpaired_prior = [i for i in range(len(prior_toks)) if i not in used_prior]
    for a_idx in unpaired_auth:
        for p_idx in unpaired_prior:
            a_set = auth_toks[a_idx]
            p_set = prior_toks[p_idx]
            proven_distinct = bool(a_set) and bool(p_set) and not _tokens_overlap(a_set, p_set)
            if not proven_distinct:
                return True
    return False


def _pair_prior_with_auth_detailed(
    auth_entries: Sequence[BookedEntry],
    prior_entries: Sequence[BookedEntry],
) -> tuple[dict[int, int], list[int], bool]:
    """Prior kayıtları eşler; token çatışmasıyla ayrılamayan eşleşmemiş çiftleri işaretler."""
    if not auth_entries or not prior_entries:
        return {}, list(range(len(prior_entries))), False
    auth_keys = [set(_scoped_voucher_keys(e)) for e in auth_entries]
    prior_keys = [set(_scoped_voucher_keys(e)) for e in prior_entries]
    auth_toks = [_entry_tokens(e) for e in auth_entries]
    prior_toks = [_entry_tokens(e) for e in prior_entries]

    used_auth: set[int] = set()
    used_prior: set[int] = set()
    auth_to_prior: dict[int, int] = {}

    _pair_by_predicate(
        auth_entries,
        prior_entries,
        used_auth,
        used_prior,
        auth_to_prior,
        lambda a_idx, _a, p_idx, _p: bool(auth_keys[a_idx] & prior_keys[p_idx]),
    )
    _pair_by_predicate(
        auth_entries,
        prior_entries,
        used_auth,
        used_prior,
        auth_to_prior,
        lambda a_idx, _a, p_idx, _p: _tokens_overlap(auth_toks[a_idx], prior_toks[p_idx]),
    )
    _pair_by_predicate(
        auth_entries,
        prior_entries,
        used_auth,
        used_prior,
        auth_to_prior,
        lambda a_idx, _a, p_idx, _p: not auth_toks[a_idx] and not prior_toks[p_idx],
    )
    kept_prior = [i for i in range(len(prior_entries)) if i not in used_prior]
    uncertain = _has_uncertain_unpaired_overlap(auth_toks, prior_toks, used_auth, used_prior)
    return auth_to_prior, kept_prior, uncertain


def _pair_prior_with_auth(
    auth_entries: Sequence[BookedEntry],
    prior_entries: Sequence[BookedEntry],
) -> tuple[dict[int, int], list[int]]:
    """Prior kayıtları yalnızca aynı fiş no, ortak token veya çift-boş durumda eşler."""
    auth_to_prior, kept_prior, _ = _pair_prior_with_auth_detailed(auth_entries, prior_entries)
    return auth_to_prior, kept_prior


def _score_row_against_entry(row: StatementRow, entry: BookedEntry) -> int:
    row_text = f"{row.counterparty} {row.sanitized_description or row.description}".strip()
    row_tokens = extract_distinctive_tokens(row_text)
    entry_tokens = _entry_tokens(entry)
    if not row_tokens or not entry_tokens:
        return 0
    score = 0
    for rtok in row_tokens:
        if rtok in entry_tokens:
            score += 2
        elif any(tokens_match_fuzzy(rtok, etok) for etok in entry_tokens):
            score += 1
    return score


def _matching_indices(
    bucket: Sequence[BookedEntry],
    target_tl: Decimal,
    *,
    is_try: bool,
    fx_tolerance: Decimal,
) -> list[int]:
    if is_try:
        return [i for i, e in enumerate(bucket) if e.amount_tl == target_tl]
    return [i for i, e in enumerate(bucket) if abs(e.amount_tl - target_tl) <= fx_tolerance]


def _pick_unique_best_row(
    row_indices: Sequence[int],
    rows: Sequence[StatementRow],
    entry: BookedEntry,
) -> tuple[int, int] | None:
    best_row: int | None = None
    best_score = 0
    tied = False
    for r_idx in row_indices:
        score = _score_row_against_entry(rows[r_idx], entry)
        if score > best_score:
            best_score = score
            best_row = r_idx
            tied = False
        elif score == best_score and score > 0:
            tied = True
    if best_row is None or best_score <= 0 or tied:
        return None
    return best_row, best_score


def _pick_unique_pair(
    row_indices: Sequence[int],
    rows: Sequence[StatementRow],
    entries: Sequence[BookedEntry],
) -> tuple[int, int] | None:
    """En yüksek pozitif skorlu benzersiz `(row_idx, entry_local_idx)` çiftini bulur."""
    best_pair: tuple[int, int] | None = None
    best_score = 0
    tied_rows: set[int] = set()
    for e_pos, entry in enumerate(entries):
        picked = _pick_unique_best_row(row_indices, rows, entry)
        if picked is None:
            continue
        r_idx, score = picked
        if score > best_score:
            best_score = score
            best_pair = (r_idx, e_pos)
            tied_rows = {r_idx}
        elif score == best_score:
            tied_rows.add(r_idx)
    if best_pair is None or len(tied_rows) > 1:
        return None
    return best_pair


class BookedLedgerIndex:
    """`(102_kodu, tarih, yön)` kovalarında tekilleştirilmiş 1-1 tüketimli defter indeksi."""

    def __init__(self) -> None:
        self._buckets: dict[tuple[str, date, str], list[BookedEntry]] = defaultdict(list)
        self._prior_buckets: dict[tuple[str, date, str], list[BookedEntry]] = defaultdict(list)
        self._auth_voucher_keys: set[tuple[str, date, str, Decimal, str]] = set()
        self._counter_buckets: dict[tuple[str, date], list[BookedEntry]] = defaultdict(list)

    def _effective_entries_for_key(self, key: tuple[str, date, str]) -> list[BookedEntry]:
        auth_by_amt: dict[Decimal, list[BookedEntry]] = defaultdict(list)
        prior_by_amt: dict[Decimal, list[BookedEntry]] = defaultdict(list)
        for e in self._buckets.get(key, ()):
            auth_by_amt[e.amount_tl].append(e)
        for e in self._prior_buckets.get(key, ()):
            prior_by_amt[e.amount_tl].append(e)
        out: list[BookedEntry] = []
        for amt in set(auth_by_amt) | set(prior_by_amt):
            auth_list = auth_by_amt.get(amt, [])
            prior_list = prior_by_amt.get(amt, [])
            _, kept_prior = _pair_prior_with_auth(auth_list, prior_list)
            out.extend(auth_list)
            out.extend(prior_list[i] for i in kept_prior)
        return out

    def __len__(self) -> int:
        total = 0
        for key in set(self._buckets) | set(self._prior_buckets):
            total += len(self._effective_entries_for_key(key))
        return total

    def add_entry(self, entry: BookedEntry) -> bool:
        """Geçerli bir `102.*` defter satırını (yetkili veya önceki çıktı) indekse ekler."""
        code = entry.account_code.strip()
        amount = quantize_money(abs(entry.amount_tl))
        if not code.startswith("102") or amount <= Decimal("0.00"):
            return False
        normalized = BookedEntry(
            account_code=code,
            entry_date=entry.entry_date,
            direction=entry.direction,
            amount_tl=amount,
            entry_no=entry.entry_no.strip(),
            source_file=entry.source_file.strip(),
            description=entry.description.strip(),
            counter_account_name=entry.counter_account_name.strip(),
            is_prior_output=entry.is_prior_output,
            evrak_no=entry.evrak_no.strip(),
        )
        key = (code, entry.entry_date, entry.direction)
        if normalized.is_prior_output:
            self._prior_buckets[key].append(normalized)
        else:
            self._buckets[key].append(normalized)
            self._auth_voucher_keys.update(_scoped_voucher_keys(normalized))
        return True

    def add_prior_output_entry(self, entry: BookedEntry) -> bool:
        """Önceki `output/*_luca*.xlsx` kaydını `is_prior_output=True` olarak ekler."""
        return self.add_entry(
            BookedEntry(
                account_code=entry.account_code,
                entry_date=entry.entry_date,
                direction=entry.direction,
                amount_tl=entry.amount_tl,
                entry_no=entry.entry_no,
                source_file=entry.source_file,
                description=entry.description,
                counter_account_name=entry.counter_account_name,
                is_prior_output=True,
                evrak_no=entry.evrak_no,
            )
        )

    def add_prior_output_entries(self, entries: Sequence[BookedEntry]) -> int:
        """Önceki `output/*_luca*.xlsx` kayıtlarını toplu ekler."""
        return sum(int(self.add_prior_output_entry(entry)) for entry in entries)

    def add_counter_entry(self, entry: BookedEntry) -> bool:
        """Grup toplamı eşleştirmesi için `102.*` dışı tekil defter bacağını ekler."""
        code = entry.account_code.strip()
        amount = quantize_money(abs(entry.amount_tl))
        if not code or code.startswith("102") or amount <= Decimal("0.00"):
            return False
        self._counter_buckets[(entry.direction, entry.entry_date)].append(
            BookedEntry(
                account_code=code,
                entry_date=entry.entry_date,
                direction=entry.direction,
                amount_tl=amount,
                entry_no=entry.entry_no.strip(),
                source_file=entry.source_file.strip(),
                description=entry.description.strip(),
                counter_account_name=entry.counter_account_name.strip(),
            )
        )
        return True

    def _index_voucher_counter_names(
        self,
        entries: Sequence[JournalEntry],
    ) -> dict[tuple[date, str], str]:
        by_voucher: dict[tuple[date, str], list[str]] = defaultdict(list)
        for item in entries:
            code = item.account_code.strip()
            if code and not code.startswith("102") and item.account_name.strip():
                by_voucher[(item.entry_date, item.entry_no.strip())].append(
                    item.account_name.strip()
                )
        return {k: " ".join(v) for k, v in by_voucher.items()}

    def _add_single_journal_leg(
        self,
        item: JournalEntry,
        *,
        code: str,
        direction: Literal["in", "out"],
        amount: Decimal,
        src: str,
        counter_name: str,
    ) -> int:
        entry = BookedEntry(
            account_code=code,
            entry_date=item.entry_date,
            direction=direction,
            amount_tl=amount,
            entry_no=item.entry_no,
            source_file=src,
            description=item.description,
            counter_account_name=counter_name,
        )
        if not code.startswith("102"):
            self.add_counter_entry(entry)
            return 0
        return int(self.add_entry(entry))

    def add_journal_entries(
        self,
        entries: Sequence[JournalEntry],
        *,
        source_file: str = "",
    ) -> int:
        """`JournalEntry` listesinden `102.*` (ve grup toplamı için diğer) bacakları ekler."""
        counter_names = self._index_voucher_counter_names(entries)
        added = 0
        for item in entries:
            code = item.account_code.strip()
            if not code:
                continue
            src = source_file or item.source
            c_name = counter_names.get((item.entry_date, item.entry_no.strip()), "")
            if item.debit > 0:
                added += self._add_single_journal_leg(
                    item, code=code, direction="in", amount=item.debit, src=src, counter_name=c_name
                )
            if item.credit > 0:
                added += self._add_single_journal_leg(
                    item,
                    code=code,
                    direction="out",
                    amount=item.credit,
                    src=src,
                    counter_name=c_name,
                )
        return added

    def _matching_effective_pool(
        self,
        key: tuple[str, date, str],
        target_tl: Decimal,
        *,
        is_try: bool,
        fx_tolerance: Decimal,
    ) -> tuple[list[int], list[int], dict[int, int], list[BookedEntry], bool]:
        auth_bucket = self._buckets.get(key) or []
        prior_bucket = self._prior_buckets.get(key) or []
        auth_idxs = _matching_indices(
            auth_bucket, target_tl, is_try=is_try, fx_tolerance=fx_tolerance
        )
        prior_idxs = _matching_indices(
            prior_bucket, target_tl, is_try=is_try, fx_tolerance=fx_tolerance
        )
        auth_cands = [auth_bucket[i] for i in auth_idxs]
        prior_cands = [prior_bucket[i] for i in prior_idxs]
        auth_to_prior, kept_prior, uncertain = _pair_prior_with_auth_detailed(
            auth_cands, prior_cands
        )
        pool = [*auth_cands, *(prior_cands[i] for i in kept_prior)]
        return auth_idxs, prior_idxs, auth_to_prior, pool, uncertain

    def _pop_from_bucket(
        self,
        key: tuple[str, date, str],
        target_tl: Decimal,
        *,
        is_try: bool,
        fx_tolerance: Decimal,
        chosen_entry: BookedEntry | None = None,
    ) -> BookedEntry | None:
        auth_bucket = self._buckets.get(key) or []
        prior_bucket = self._prior_buckets.get(key) or []
        auth_idxs, prior_idxs, auth_to_prior, pool, _ = self._matching_effective_pool(
            key, target_tl, is_try=is_try, fx_tolerance=fx_tolerance
        )
        if not pool:
            return None
        target_entry = chosen_entry or min(pool, key=lambda e: abs(e.amount_tl - target_tl))
        if target_entry.is_prior_output:
            for p_idx in prior_idxs:
                if prior_bucket[p_idx] == target_entry:
                    return prior_bucket.pop(p_idx)
            return None
        for a_pos, a_idx in enumerate(auth_idxs):
            if auth_bucket[a_idx] == target_entry:
                hit = auth_bucket.pop(a_idx)
                paired_p_pos = auth_to_prior.get(a_pos)
                if paired_p_pos is not None:
                    prior_bucket.pop(prior_idxs[paired_p_pos])
                return hit
        return None

    def consume(
        self,
        bank_account_code: str,
        row: StatementRow,
        *,
        fx_tolerance: Decimal = FX_TL_TOLERANCE,
    ) -> BookedEntry | None:
        """Defterde eşleşen bir `102.*` kaydını 1-1 tüketip döndürür; yoksa `None`."""
        key = (bank_account_code.strip(), row.txn_date, row.direction)
        curr = (row.currency or "TRY").upper()
        if curr == "TRY":
            target = quantize_money(row.abs_amount)
            return self._pop_from_bucket(key, target, is_try=True, fx_tolerance=fx_tolerance)
        tl_val = resolve_row_tl_amount(row)
        if tl_val is None or tl_val <= Decimal("0.00"):
            return None
        return self._pop_from_bucket(key, tl_val, is_try=False, fx_tolerance=fx_tolerance)

    @staticmethod
    def _append_ambiguous(
        ambiguous: dict[int, str],
        r_idx: int,
        note: str,
    ) -> None:
        existing = ambiguous.get(r_idx)
        if existing and note not in existing:
            ambiguous[r_idx] = f"{existing} | {note}"
        elif not existing:
            ambiguous[r_idx] = note

    def _consume_remaining_tied(
        self,
        key: tuple[str, date, str],
        remaining: list[int],
        slots_left: int,
        target_tl: Decimal,
        *,
        is_try: bool,
        fx_tolerance: Decimal,
        matched: dict[int, BookedEntry],
        ambiguous: dict[int, str],
    ) -> None:
        suppressed = 0
        for r_idx in remaining[:slots_left]:
            hit = self._pop_from_bucket(key, target_tl, is_try=is_try, fx_tolerance=fx_tolerance)
            if hit is not None:
                matched[r_idx] = hit
                suppressed += 1
        note = _ambiguous_reason(max(1, suppressed))
        for r_idx in remaining:
            self._append_ambiguous(ambiguous, r_idx, note)

    @staticmethod
    def _tag_uncertain_overlap(
        group_indices: Sequence[int],
        ambiguous: dict[int, str],
    ) -> None:
        for r_idx in group_indices:
            BookedLedgerIndex._append_ambiguous(ambiguous, r_idx, UNCERTAIN_PRIOR_OVERLAP_REASON)

    def _resolve_competing_group(
        self,
        key: tuple[str, date, str],
        group_indices: list[int],
        rows: Sequence[StatementRow],
        target_tl: Decimal,
        *,
        is_try: bool,
        fx_tolerance: Decimal,
        matched: dict[int, BookedEntry],
        ambiguous: dict[int, str],
    ) -> None:
        _, _, _, pool, uncertain = self._matching_effective_pool(
            key, target_tl, is_try=is_try, fx_tolerance=fx_tolerance
        )
        slots = len(pool)
        if slots == 0:
            return
        if uncertain:
            self._tag_uncertain_overlap(group_indices, ambiguous)

        remaining = list(group_indices)
        if len(remaining) <= slots:
            for r_idx in remaining:
                hit = self._pop_from_bucket(
                    key, target_tl, is_try=is_try, fx_tolerance=fx_tolerance
                )
                if hit is not None:
                    matched[r_idx] = hit
            return

        used_slots = 0
        while used_slots < slots and remaining:
            _, _, _, active_pool, _ = self._matching_effective_pool(
                key, target_tl, is_try=is_try, fx_tolerance=fx_tolerance
            )
            picked = _pick_unique_pair(remaining, rows, active_pool)
            if picked is None:
                self._consume_remaining_tied(
                    key,
                    remaining,
                    slots - used_slots,
                    target_tl,
                    is_try=is_try,
                    fx_tolerance=fx_tolerance,
                    matched=matched,
                    ambiguous=ambiguous,
                )
                return
            r_idx, e_pos = picked
            hit = self._pop_from_bucket(
                key,
                target_tl,
                is_try=is_try,
                fx_tolerance=fx_tolerance,
                chosen_entry=active_pool[e_pos],
            )
            if hit is not None:
                matched[r_idx] = hit
            remaining.remove(r_idx)
            used_slots += 1

    def resolve_booked_matches(
        self,
        bank_account_code: str,
        rows: Sequence[StatementRow],
        *,
        fx_tolerance: Decimal = FX_TL_TOLERANCE,
    ) -> tuple[dict[int, BookedEntry], dict[int, str]]:
        """Toplu defter eşleştirmesi yapar; aynı gün/tutarlı belirsiz satırları işaretler."""
        clean_code = bank_account_code.strip()
        groups: dict[tuple[date, str, Decimal, bool], list[int]] = defaultdict(list)
        for idx, row in enumerate(rows):
            is_try = (row.currency or "TRY").upper() == "TRY"
            tl_val = quantize_money(row.abs_amount) if is_try else resolve_row_tl_amount(row)
            if tl_val is None or tl_val <= Decimal("0.00"):
                continue
            groups[(row.txn_date, row.direction, tl_val, is_try)].append(idx)

        matched: dict[int, BookedEntry] = {}
        ambiguous: dict[int, str] = {}
        for (txn_date, direction, target_tl, is_try), group_indices in groups.items():
            key = (clean_code, txn_date, direction)
            self._resolve_competing_group(
                key,
                group_indices,
                rows,
                target_tl,
                is_try=is_try,
                fx_tolerance=fx_tolerance,
                matched=matched,
                ambiguous=ambiguous,
            )
        return matched, ambiguous

    def iter_entries(self) -> list[BookedEntry]:
        """İndeksteki yetkili ve tekilleştirilmiş önceki çıktı `102.*` kayıtlarını döndürür."""
        out: list[BookedEntry] = []
        for key in set(self._buckets) | set(self._prior_buckets):
            out.extend(self._effective_entries_for_key(key))
        return out

    def find_opposite_102_account(
        self,
        bank_account_code: str,
        row: StatementRow,
        *,
        day_tolerance: int = VIRMAN_DAY_TOLERANCE,
        amount_tolerance: Decimal = FX_TL_TOLERANCE,
    ) -> str | None:
        """Aynı tarih (±1 iş günü), aynı TL tutar, zıt yönlü başka bir `102.*` hesabı döndürür."""
        clean_bank = bank_account_code.strip()
        opposite_dir = "out" if row.direction == "in" else "in"
        target_tl = resolve_row_tl_amount(row)
        if target_tl is None or target_tl <= Decimal("0.00"):
            return None
        matches: set[str] = set()
        for (acc_code, entry_date, entry_dir), entries in self._buckets.items():
            if acc_code == clean_bank or entry_dir != opposite_dir:
                continue
            if abs((row.txn_date - entry_date).days) > day_tolerance:
                continue
            if any(abs(e.amount_tl - target_tl) <= amount_tolerance for e in entries):
                matches.add(acc_code)
        return next(iter(matches)) if len(matches) == 1 else None

    def _iter_group_candidates(
        self,
        clean_bank: str,
        opposite_dir: str,
        txn_date: date,
        day_tolerance: int,
    ) -> list[BookedEntry]:
        candidates: list[BookedEntry] = []
        for (acc_code, entry_date, entry_dir), entries in self._buckets.items():
            if (
                acc_code != clean_bank
                and entry_dir == opposite_dir
                and abs((txn_date - entry_date).days) <= day_tolerance
            ):
                candidates.extend(entries)
        for delta in range(-day_tolerance, day_tolerance + 1):
            day_key = (opposite_dir, txn_date + timedelta(days=delta))
            entries = self._counter_buckets.get(day_key)
            if entries:
                candidates.extend(entries)
        return candidates

    def find_group_total_counter_account(
        self,
        bank_account_code: str,
        *,
        txn_date: date,
        direction: Literal["in", "out"],
        total_tl: Decimal,
        day_tolerance: int = VIRMAN_DAY_TOLERANCE,
        amount_tolerance: Decimal = FX_TL_TOLERANCE,
    ) -> str | None:
        """Parçalı transfer grup toplamıyla eşleşen tekil karşı hesabı bulur."""
        target_tl = quantize_money(abs(total_tl))
        if target_tl <= Decimal("0.00"):
            return None
        opposite_dir = "out" if direction == "in" else "in"
        hits: list[str] = []
        candidates = self._iter_group_candidates(
            bank_account_code.strip(),
            opposite_dir,
            txn_date,
            max(0, day_tolerance),
        )
        for entry in candidates:
            if abs(entry.amount_tl - target_tl) <= amount_tolerance:
                hits.append(entry.account_code)
                if len(hits) > 1:
                    return None
        return hits[0] if len(hits) == 1 else None

    def _record_journal_months(
        self,
        entries: Sequence[JournalEntry],
        covered_months: set[tuple[str, int, int]],
    ) -> None:
        for item in entries:
            if item.account_code.startswith("102"):
                covered_months.add(
                    (item.account_code.strip(), item.entry_date.year, item.entry_date.month)
                )

    def _ingest_edefter_files(
        self,
        edefter_files: Sequence[Path],
        journal_cache: dict[Path, list[JournalEntry]] | None = None,
    ) -> set[tuple[str, int, int]]:
        covered: set[tuple[str, int, int]] = set()
        for path in edefter_files:
            resolved = path.resolve()
            if journal_cache is not None and resolved in journal_cache:
                entries = journal_cache[resolved]
            else:
                entries = (
                    read_edefter_xml(path)
                    if path.suffix.lower() == ".xml"
                    else read_edefter_zip(path)
                )
                if journal_cache is not None:
                    journal_cache[resolved] = entries
            self.add_journal_entries(entries, source_file=path.name)
            self._record_journal_months(entries, covered)
        return covered

    def _ingest_yevmiye_files(
        self,
        yevmiye_files: Sequence[Path],
        covered_months: set[tuple[str, int, int]],
        journal_cache: dict[Path, list[JournalEntry]] | None = None,
    ) -> set[tuple[str, int, int]]:
        yevmiye_months: set[tuple[str, int, int]] = set()
        for path in yevmiye_files:
            resolved = path.resolve()
            if journal_cache is not None and resolved in journal_cache:
                raw_entries = journal_cache[resolved]
            else:
                raw_entries = parse_luca_yevmiye_xlsx(path)
                if journal_cache is not None:
                    journal_cache[resolved] = raw_entries
            filtered = [
                item
                for item in raw_entries
                if (item.account_code.strip(), item.entry_date.year, item.entry_date.month)
                not in covered_months
            ]
            self.add_journal_entries(filtered, source_file=path.name)
            self._record_journal_months(filtered, yevmiye_months)
        return yevmiye_months

    def _ingest_muavin_files(
        self,
        muavin_files: Sequence[Path],
        covered_months: set[tuple[str, int, int]],
        muavin_cache: dict[Path, list[BookedEntry]] | None = None,
    ) -> None:
        for muavin_path in muavin_files:
            if not muavin_path.is_file():
                continue
            resolved = muavin_path.resolve()
            if muavin_cache is not None and resolved in muavin_cache:
                parsed_entries = muavin_cache[resolved]
            else:
                parsed_entries = parse_luca_muavin_xlsx(muavin_path)
                if muavin_cache is not None:
                    muavin_cache[resolved] = parsed_entries
            for entry in parsed_entries:
                key = (entry.account_code.strip(), entry.entry_date.year, entry.entry_date.month)
                if key not in covered_months:
                    self.add_entry(entry)

    @classmethod
    def from_files(
        cls,
        *,
        journal_files: Sequence[Path] = (),
        muavin_files: Sequence[Path] = (),
        journal_cache: dict[Path, list[JournalEntry]] | None = None,
        muavin_cache: dict[Path, list[BookedEntry]] | None = None,
        prior_output_dir: Path | None = None,
        prior_output_entries: Sequence[BookedEntry] = (),
    ) -> BookedLedgerIndex:
        """Öncelik sırasıyla (`e-Defter > Yevmiye XLSX > Muavin XLSX`) + önceki çıktı kurar."""
        index = cls()
        edefter_files = [
            p for p in journal_files if p.is_file() and p.suffix.lower() in (".xml", ".zip")
        ]
        yevmiye_files = [
            p for p in journal_files if p.is_file() and p.suffix.lower() in (".xlsx", ".xlsm")
        ]
        covered_months = index._ingest_edefter_files(edefter_files, journal_cache=journal_cache)
        covered_months |= index._ingest_yevmiye_files(
            yevmiye_files, covered_months, journal_cache=journal_cache
        )
        index._ingest_muavin_files(muavin_files, covered_months, muavin_cache=muavin_cache)
        if prior_output_dir is not None:
            index.add_prior_output_entries(load_prior_luca_outputs(prior_output_dir))
        if prior_output_entries:
            index.add_prior_output_entries(prior_output_entries)
        return index


def _cell_at(row: Sequence[Any], idx: int | None) -> Any:
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _extract_header_102_code(rows: Sequence[Sequence[Any]]) -> str:
    for row in rows:
        for cell in row:
            if cell is None:
                continue
            match = ACCOUNT_102_RE.search(str(cell))
            if match:
                return match.group(1).strip()
    return ""


def _resolve_muavin_row_account(
    raw_code: Any,
    has_code_col: bool,
    default_account_code: str,
    active_account_code: str,
) -> tuple[str, str]:
    new_active = active_account_code
    if raw_code is not None and str(raw_code).strip():
        cand = str(raw_code).strip()
        if ACCOUNT_102_RE.match(cand):
            return cand, cand
        code_match = ACCOUNT_102_RE.search(cand)
        if code_match:
            return code_match.group(1), code_match.group(1)
        if has_code_col and not default_account_code:
            return "", new_active
    return new_active, new_active


def _build_muavin_entries(
    row: Sequence[Any],
    mapping: dict[str, int],
    *,
    account_code: str,
    active_date: date | None,
    active_entry_no: str,
    source_file: str,
    is_prior_output: bool = False,
) -> list[BookedEntry]:
    row_date = parse_date(_cell_at(row, mapping.get("entry_date"))) or active_date
    if row_date is None or not account_code.startswith("102"):
        return []
    raw_no = _cell_at(row, mapping.get("entry_no"))
    entry_no = clean_reference(raw_no) or active_entry_no
    evrak_no = clean_reference(_cell_at(row, mapping.get("evrak_no")))
    raw_desc = _cell_at(row, mapping.get("description"))
    description = str(raw_desc).strip() if raw_desc is not None else ""

    debit = parse_turkish_decimal(_cell_at(row, mapping.get("debit")), Decimal("0.00"))
    credit = parse_turkish_decimal(_cell_at(row, mapping.get("credit")), Decimal("0.00"))
    out: list[BookedEntry] = []
    if debit and debit > 0:
        out.append(
            BookedEntry(
                account_code=account_code,
                entry_date=row_date,
                direction="in",
                amount_tl=quantize_money(debit),
                entry_no=entry_no,
                source_file=source_file,
                description=description,
                is_prior_output=is_prior_output,
                evrak_no=evrak_no,
            )
        )
    if credit and credit > 0:
        out.append(
            BookedEntry(
                account_code=account_code,
                entry_date=row_date,
                direction="out",
                amount_tl=quantize_money(credit),
                entry_no=entry_no,
                source_file=source_file,
                description=description,
                is_prior_output=is_prior_output,
                evrak_no=evrak_no,
            )
        )
    return out


def parse_prior_luca_output_xlsx(path: Path) -> list[BookedEntry]:
    """Önceki `*_luca*.xlsx` çıktısından (tüm sayfalardan) `102.*` fiş satırlarını okur."""
    try:
        sheets = read_xlsx_all_sheets(path)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile):
        return []
    aliases = {
        "entry_no": ("fis no",),
        "evrak_no": ("evrak no",),
        "entry_date": ("fis tarihi", "belge tarihi"),
        "account_code": ("hesap kodu",),
        "description": ("detay aciklama", "fis aciklama"),
        "debit": ("borc tutari", "borc"),
        "credit": ("alacak tutari", "alacak"),
    }
    entries: list[BookedEntry] = []
    for _, rows in sheets:
        if len(rows) < 2:
            continue
        header_info = find_header_row(
            rows,
            [aliases["account_code"], aliases["debit"], aliases["credit"]],
            min_matches=3,
            max_scan=5,
        )
        if header_info is None:
            continue
        header_idx, headers = header_info
        mapping = map_header_indices(headers, aliases)
        for row in rows[header_idx + 1 :]:
            raw_code = _cell_at(row, mapping.get("account_code"))
            code = str(raw_code).strip() if raw_code is not None else ""
            if not code.startswith("102"):
                continue
            entries.extend(
                _build_muavin_entries(
                    row,
                    mapping,
                    account_code=code,
                    active_date=None,
                    active_entry_no="",
                    source_file=path.name,
                    is_prior_output=True,
                )
            )
    return entries


def load_prior_luca_outputs(output_dir: Path) -> list[BookedEntry]:
    """`output/` klasöründeki mevcut `*_luca*.xlsx` dosyalarından `102.*` satırlarını okur."""
    if not output_dir.is_dir():
        return []
    entries: list[BookedEntry] = []
    for path in sorted(output_dir.glob("*_luca*.xlsx")):
        if not path.is_file() or path.name.startswith("~$"):
            continue
        entries.extend(parse_prior_luca_output_xlsx(path))
    return entries


def _is_muavin_summary_row(
    row: Sequence[Any],
    *,
    description_idx: int | None = None,
) -> bool:
    for idx, cell in enumerate(row):
        if cell is None or idx == description_idx:
            continue
        folded = fold_turkish(str(cell))
        if folded and _SUMMARY_ANCHOR_RE.match(folded):
            return True
    return False


def _parse_muavin_sheet_rows(rows: list[list[Any]], source_file: str) -> list[BookedEntry]:
    header_info = find_header_row(
        rows,
        [MUAVIN_ALIASES["entry_date"], MUAVIN_ALIASES["debit"], MUAVIN_ALIASES["credit"]],
        min_matches=2,
        max_scan=30,
    )
    if header_info is None:
        return []
    header_idx, headers = header_info
    mapping = map_header_indices(headers, MUAVIN_ALIASES)
    if "debit" not in mapping and "credit" not in mapping:
        return []

    desc_idx = mapping.get("description")
    default_account_code = _extract_header_102_code(rows[:header_idx])
    active_account_code = default_account_code
    active_entry_no = ""
    active_date: date | None = None
    entries: list[BookedEntry] = []

    for row in rows[header_idx + 1 :]:
        banner = parse_luca_voucher_banner(row)
        if banner is not None:
            active_entry_no, active_date, _ = banner
            continue
        if _is_muavin_summary_row(row, description_idx=desc_idx):
            continue
        row_account, active_account_code = _resolve_muavin_row_account(
            _cell_at(row, mapping.get("account_code")),
            "account_code" in mapping,
            default_account_code,
            active_account_code,
        )
        if not row_account.startswith("102"):
            continue
        entries.extend(
            _build_muavin_entries(
                row,
                mapping,
                account_code=row_account,
                active_date=active_date,
                active_entry_no=active_entry_no,
                source_file=source_file,
            )
        )
    return entries


def parse_luca_muavin_xlsx(path: Path) -> list[BookedEntry]:
    """Luca 102 Muavin XLSX dosyasındaki tüm sayfalardan `102.*` hareketlerini okur."""
    entries: list[BookedEntry] = []
    for _, rows in read_xlsx_all_sheets(path):
        entries.extend(_parse_muavin_sheet_rows(rows, path.name))
    return entries
