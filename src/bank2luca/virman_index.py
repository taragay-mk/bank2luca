"""İki turlu çapraz ekstre / defter / önceki çıktı şirket içi virman indeksi."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Literal

from bank2luca.booked_ledger import BookedEntry, BookedLedgerIndex, load_prior_luca_outputs
from bank2luca.luca_writer import quantize_money
from bank2luca.models import (
    FX_TL_TOLERANCE,
    VIRMAN_DAY_TOLERANCE,
    StatementRow,
    resolve_row_tl_amount,
)

FX_LEDGER_REL_TOLERANCE = Decimal("0.03")


def _matches_entry_amount(
    entry: CrossStatementEntry,
    row_curr: str,
    row_amt: Decimal,
    row_tl: Decimal | None,
) -> bool:
    if entry.currency == row_curr:
        return abs(entry.amount - row_amt) <= FX_TL_TOLERANCE
    if entry.currency != "TRY" or row_tl is None or row_tl <= Decimal("0.00"):
        return False
    # e-Defter / Luca Yevmiye kayıtlarında döviz tutarı olmadığından %3 kur sapmasına izin verilir.
    tol = (row_tl * FX_LEDGER_REL_TOLERANCE) if entry.booked else FX_TL_TOLERANCE
    return abs(entry.amount - row_tl) <= max(FX_TL_TOLERANCE, tol)


@dataclass(frozen=True)
class CrossStatementEntry:
    """1. tur çapraz ekstre / önceki çıktı / defter virman indeks kaydı."""

    bank_code: str
    txn_date: date
    direction: Literal["in", "out"]
    amount: Decimal
    currency: str
    source_file: str
    reference: str = ""
    booked: bool = False


class CrossStatementIndex:
    """Tüm ekstreler, `booked_ledger` ve önceki `*_luca*.xlsx` için 2-turlu virman indeksi."""

    def __init__(self) -> None:
        self._entries: list[CrossStatementEntry] = []

    def __len__(self) -> int:
        return len(self._entries)

    def add_statement_rows(
        self,
        bank_code: str,
        rows: Sequence[StatementRow],
        *,
        source_file: str = "",
    ) -> int:
        """1. turda tek bir ekstrenin normalize satırlarını indekse ekler."""
        clean_bank = bank_code.strip()
        if not clean_bank.startswith("102"):
            return 0
        added = 0
        for row in rows:
            amt = quantize_money(row.abs_amount)
            if amt <= Decimal("0.00"):
                continue
            self._entries.append(
                CrossStatementEntry(
                    bank_code=clean_bank,
                    txn_date=row.txn_date,
                    direction=row.direction,
                    amount=amt,
                    currency=(row.currency or "TRY").upper(),
                    source_file=source_file or row.source_file,
                    reference=row.reference.strip(),
                    booked=False,
                )
            )
            added += 1
        return added

    def add_booked_entries(self, entries: Sequence[BookedEntry]) -> int:
        """Defter veya önceki `*_luca*.xlsx` `102.*` kayıtlarını indekse ekler."""
        added = 0
        for item in entries:
            if not item.account_code.startswith("102") or item.amount_tl <= Decimal("0.00"):
                continue
            self._entries.append(
                CrossStatementEntry(
                    bank_code=item.account_code.strip(),
                    txn_date=item.entry_date,
                    direction=item.direction,
                    amount=quantize_money(item.amount_tl),
                    currency="TRY",
                    source_file=item.source_file,
                    reference=item.entry_no.strip(),
                    booked=True,
                )
            )
            added += 1
        return added

    def find_counter_leg(
        self,
        bank_code: str,
        row: StatementRow,
    ) -> CrossStatementEntry | None:
        """Farklı `102.*` hesabında zıt yönlü, aynı tutarlı (±1 iş günü) karşı bacağı bulur."""
        clean_bank = bank_code.strip()
        opposite_dir = "out" if row.direction == "in" else "in"
        row_curr = (row.currency or "TRY").upper()
        row_amt = quantize_money(row.abs_amount)
        row_tl = resolve_row_tl_amount(row)
        matches: list[CrossStatementEntry] = []
        for entry in self._entries:
            if entry.bank_code == clean_bank or entry.direction != opposite_dir:
                continue
            if abs((row.txn_date - entry.txn_date).days) > VIRMAN_DAY_TOLERANCE:
                continue
            if not _matches_entry_amount(entry, row_curr, row_amt, row_tl):
                continue
            matches.append(entry)
        return _select_best_counter_leg(matches, row)


def _select_best_counter_leg(
    matches: list[CrossStatementEntry],
    row: StatementRow,
) -> CrossStatementEntry | None:
    if not matches:
        return None
    row_ref = row.reference.strip()
    if row_ref:
        ref_hits = [m for m in matches if m.reference and m.reference == row_ref]
        if len(ref_hits) == 1:
            return ref_hits[0]
        if ref_hits:
            matches = ref_hits
    same_day = [m for m in matches if m.txn_date == row.txn_date]
    if len(same_day) == 1:
        return same_day[0]
    return matches[0] if len(matches) == 1 else None


def build_cross_statement_index(
    statement_batches: Sequence[tuple[str, Sequence[StatementRow], str]],
    *,
    booked_ledger: BookedLedgerIndex | None = None,
    prior_output_dir: Path | None = None,
) -> CrossStatementIndex:
    """1. turda ekstreleri, defteri ve önceki `*_luca*.xlsx` çıktılarını indeksler."""
    index = CrossStatementIndex()
    for bank_code, rows, source_file in statement_batches:
        index.add_statement_rows(bank_code, rows, source_file=source_file)
    if booked_ledger is not None:
        index.add_booked_entries(booked_ledger.iter_entries())
    if prior_output_dir is not None:
        index.add_booked_entries(load_prior_luca_outputs(prior_output_dir))
    return index


class IntraCompanyTransferRegistry:
    """Çoklu ekstre çalışmasında `102 ↔ 102` mükerrer virman/döviz takibi yapar."""

    def __init__(self) -> None:
        self._records: list[tuple[date, str, str, Decimal, str, str]] = []

    def find_opposite_102(
        self,
        *,
        txn_date: date,
        bank_code: str,
        tl_amount: Decimal | None,
    ) -> str | None:
        """Diğer ekstrelerde aynı tarih (±1 iş günü) ve tutarda kayıtlı karşı `102.*` bulur."""
        if tl_amount is None or tl_amount <= Decimal("0.00"):
            return None
        amount_q = quantize_money(abs(tl_amount))
        matches: set[str] = set()
        for rec_date, rec_a, rec_b, rec_amt, _rec_file, rec_bank in self._records:
            if rec_bank == bank_code or bank_code not in (rec_a, rec_b):
                continue
            if abs((txn_date - rec_date).days) > VIRMAN_DAY_TOLERANCE:
                continue
            if abs(amount_q - rec_amt) <= FX_TL_TOLERANCE:
                matches.add(rec_bank)
        return next(iter(matches)) if len(matches) == 1 else None

    def check_and_register(
        self,
        *,
        txn_date: date,
        bank_code: str,
        counter_code: str,
        tl_amount: Decimal | None,
        source_file: str,
    ) -> tuple[str, str] | None:
        """Eşleşen ters bacak daha önce kaydedildiyse `(orig_file, orig_bank)` döndürür."""
        if not bank_code.startswith("102") or not counter_code.startswith("102"):
            return None
        if tl_amount is None or tl_amount <= Decimal("0.00"):
            return None
        pair = (min(bank_code, counter_code), max(bank_code, counter_code))
        amount_q = quantize_money(abs(tl_amount))
        for rec_date, rec_a, rec_b, rec_amt, rec_file, rec_bank in self._records:
            if (rec_a, rec_b) != pair or rec_bank == bank_code:
                continue
            if abs((txn_date - rec_date).days) > VIRMAN_DAY_TOLERANCE:
                continue
            if abs(amount_q - rec_amt) <= FX_TL_TOLERANCE:
                return rec_file, rec_bank
        self._records.append((txn_date, pair[0], pair[1], amount_q, source_file, bank_code))
        return None
