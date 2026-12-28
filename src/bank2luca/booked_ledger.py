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
from bank2luca.luca_writer import quantize_money
from bank2luca.models import (
    FX_TL_TOLERANCE,
    VIRMAN_DAY_TOLERANCE,
    JournalEntry,
    StatementRow,
    resolve_row_tl_amount,
)
from bank2luca.tabular import (
    clean_reference,
    find_header_row,
    fold_turkish,
    map_header_indices,
    parse_date,
    parse_turkish_decimal,
    read_xlsx_all_sheets,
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


class BookedLedgerIndex:
    """`(102_kodu, tarih, yön)` kovalarında 1-1 tüketimli (`multiset`) defter indeksi."""

    def __init__(self) -> None:
        self._buckets: dict[tuple[str, date, str], list[BookedEntry]] = defaultdict(list)
        self._counter_buckets: dict[tuple[str, date], list[BookedEntry]] = defaultdict(list)
        self._total = 0

    def __len__(self) -> int:
        return self._total

    def add_entry(self, entry: BookedEntry) -> bool:
        """Geçerli bir `102.*` defter satırını indekse ekler."""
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
        )
        self._buckets[(code, entry.entry_date, entry.direction)].append(normalized)
        self._total += 1
        return True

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
            )
        )
        return True

    def add_journal_entries(
        self,
        entries: Sequence[JournalEntry],
        *,
        source_file: str = "",
    ) -> int:
        """`JournalEntry` listesinden `102.*` (ve grup toplamı için diğer) bacakları ekler."""
        added = 0
        for item in entries:
            code = item.account_code.strip()
            if not code:
                continue
            src = source_file or item.source
            if not code.startswith("102"):
                if item.debit > 0:
                    self.add_counter_entry(
                        BookedEntry(
                            account_code=code,
                            entry_date=item.entry_date,
                            direction="in",
                            amount_tl=item.debit,
                            entry_no=item.entry_no,
                            source_file=src,
                        )
                    )
                if item.credit > 0:
                    self.add_counter_entry(
                        BookedEntry(
                            account_code=code,
                            entry_date=item.entry_date,
                            direction="out",
                            amount_tl=item.credit,
                            entry_no=item.entry_no,
                            source_file=src,
                        )
                    )
                continue
            if item.debit > 0:
                ok = self.add_entry(
                    BookedEntry(
                        account_code=code,
                        entry_date=item.entry_date,
                        direction="in",
                        amount_tl=item.debit,
                        entry_no=item.entry_no,
                        source_file=src,
                    )
                )
                added += int(ok)
            if item.credit > 0:
                ok = self.add_entry(
                    BookedEntry(
                        account_code=code,
                        entry_date=item.entry_date,
                        direction="out",
                        amount_tl=item.credit,
                        entry_no=item.entry_no,
                        source_file=src,
                    )
                )
                added += int(ok)
        return added

    def consume(
        self,
        bank_account_code: str,
        row: StatementRow,
        *,
        fx_tolerance: Decimal = FX_TL_TOLERANCE,
    ) -> BookedEntry | None:
        """Defterde eşleşen bir `102.*` kaydını 1-1 tüketip döndürür; yoksa `None`."""
        code = bank_account_code.strip()
        bucket = self._buckets.get((code, row.txn_date, row.direction))
        if not bucket:
            return None

        curr = (row.currency or "TRY").upper()
        if curr == "TRY":
            target = quantize_money(row.abs_amount)
            for idx, entry in enumerate(bucket):
                if entry.amount_tl == target:
                    self._total -= 1
                    return bucket.pop(idx)
            return None

        tl_val = resolve_row_tl_amount(row)
        if tl_val is None or tl_val <= Decimal("0.00"):
            return None
        best_idx: int | None = None
        best_diff: Decimal | None = None
        for idx, entry in enumerate(bucket):
            diff = abs(entry.amount_tl - tl_val)
            if diff <= fx_tolerance and (best_diff is None or diff < best_diff):
                best_diff = diff
                best_idx = idx
        if best_idx is None:
            return None
        self._total -= 1
        return bucket.pop(best_idx)

    def iter_entries(self) -> list[BookedEntry]:
        """İndeksteki tüm `102.*` kayıtlarını liste olarak döndürür (çapraz virman için)."""
        out: list[BookedEntry] = []
        for entries in self._buckets.values():
            out.extend(entries)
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
    ) -> BookedLedgerIndex:
        """Öncelik sırasıyla (`e-Defter > Yevmiye XLSX > Muavin XLSX`) tekilleştirerek kurar."""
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
) -> list[BookedEntry]:
    row_date = parse_date(_cell_at(row, mapping.get("entry_date"))) or active_date
    if row_date is None or not account_code.startswith("102"):
        return []
    raw_no = _cell_at(row, mapping.get("entry_no"))
    entry_no = clean_reference(raw_no) or active_entry_no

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
        "entry_date": ("fis tarihi", "belge tarihi"),
        "account_code": ("hesap kodu",),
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
