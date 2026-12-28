"""İki turlu çapraz ekstre / defter / önceki çıktı şirket içi virman indeksi."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Literal

from bank2luca.booked_ledger import BookedEntry, BookedLedgerIndex, load_prior_luca_outputs
from bank2luca.chart import ChartOfAccounts
from bank2luca.luca_writer import quantize_money
from bank2luca.models import (
    FX_TL_TOLERANCE,
    UNMATCHED_FALLBACK_CODE,
    VIRMAN_DAY_TOLERANCE,
    MatchDecision,
    StatementRow,
    resolve_row_tl_amount,
)
from bank2luca.sanitizer import normalize_matching_key

FX_LEDGER_REL_TOLERANCE = Decimal("0.03")


def _matches_entry_amount(
    entry: CrossStatementEntry,
    row_curr: str,
    row_amt: Decimal,
    row_tl: Decimal | None,
) -> bool:
    if entry.currency == row_curr:
        return abs(entry.amount - row_amt) <= FX_TL_TOLERANCE
    entry_tl = (
        entry.tl_amount
        if entry.tl_amount is not None
        else (entry.amount if entry.currency == "TRY" else None)
    )
    if entry_tl is None or entry_tl <= Decimal("0.00"):
        return False
    if row_tl is None or row_tl <= Decimal("0.00"):
        return False
    # e-Defter / Luca Yevmiye kayıtlarında döviz tutarı olmadığından %3 kur sapmasına izin verilir.
    tol = (max(entry_tl, row_tl) * FX_LEDGER_REL_TOLERANCE) if entry.booked else FX_TL_TOLERANCE
    return abs(entry_tl - row_tl) <= max(FX_TL_TOLERANCE, tol)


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
    tl_amount: Decimal | None = None


class CrossStatementIndex:
    """Tüm ekstreler, `booked_ledger` ve önceki `*_luca*.xlsx` için 2-turlu virman indeksi."""

    def __init__(self) -> None:
        self._entries: list[CrossStatementEntry] = []
        self._by_dir_date: dict[tuple[str, date], list[CrossStatementEntry]] = defaultdict(list)

    def __len__(self) -> int:
        return len(self._entries)

    def _append_entry(self, entry: CrossStatementEntry) -> None:
        self._entries.append(entry)
        self._by_dir_date[(entry.direction, entry.txn_date)].append(entry)

    def _iter_window(
        self,
        direction: str,
        txn_date: date,
        day_tolerance: int,
    ) -> list[CrossStatementEntry]:
        out: list[CrossStatementEntry] = []
        for delta in range(-day_tolerance, day_tolerance + 1):
            bucket = self._by_dir_date.get((direction, txn_date + timedelta(days=delta)))
            if bucket:
                out.extend(bucket)
        return out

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
            self._append_entry(
                CrossStatementEntry(
                    bank_code=clean_bank,
                    txn_date=row.txn_date,
                    direction=row.direction,
                    amount=amt,
                    currency=(row.currency or "TRY").upper(),
                    source_file=source_file or row.source_file,
                    reference=row.reference.strip(),
                    booked=False,
                    tl_amount=resolve_row_tl_amount(row),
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
            amt_tl = quantize_money(item.amount_tl)
            self._append_entry(
                CrossStatementEntry(
                    bank_code=item.account_code.strip(),
                    txn_date=item.entry_date,
                    direction=item.direction,
                    amount=amt_tl,
                    currency="TRY",
                    source_file=item.source_file,
                    reference=item.entry_no.strip(),
                    booked=True,
                    tl_amount=amt_tl,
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
        for entry in self._iter_window(opposite_dir, row.txn_date, VIRMAN_DAY_TOLERANCE):
            if entry.bank_code == clean_bank:
                continue
            if not _matches_entry_amount(entry, row_curr, row_amt, row_tl):
                continue
            matches.append(entry)
        return _select_best_counter_leg(matches, row)

    def find_group_counter_leg(
        self,
        bank_code: str,
        *,
        txn_date: date,
        direction: Literal["in", "out"],
        currency: str,
        total_amount: Decimal,
        total_tl: Decimal | None = None,
        day_tolerance: int = VIRMAN_DAY_TOLERANCE,
    ) -> CrossStatementEntry | None:
        """Grup toplamıyla eşleşen tekil zıt yönlü `102.*` karşı bacağını döndürür."""
        clean_bank = bank_code.strip()
        opposite_dir = "out" if direction == "in" else "in"
        row_curr = (currency or "TRY").upper()
        total_q = quantize_money(abs(total_amount))
        total_tl_q = quantize_money(abs(total_tl)) if total_tl is not None else None
        matches: list[CrossStatementEntry] = []
        for entry in self._iter_window(opposite_dir, txn_date, max(0, day_tolerance)):
            if entry.bank_code == clean_bank:
                continue
            if not _matches_entry_amount(entry, row_curr, total_q, total_tl_q):
                continue
            matches.append(entry)
            if len(matches) > 1:
                return None
        return matches[0] if len(matches) == 1 else None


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
        self._by_pair_date: dict[
            tuple[str, str, date], list[tuple[Decimal, str, str, str | None]]
        ] = defaultdict(list)
        self._by_bank_date: dict[tuple[str, date], list[tuple[str, str, Decimal, str, str]]] = (
            defaultdict(list)
        )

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
        for delta in range(-VIRMAN_DAY_TOLERANCE, VIRMAN_DAY_TOLERANCE + 1):
            bucket = self._by_bank_date.get((bank_code, txn_date + timedelta(days=delta)))
            if not bucket:
                continue
            for _rec_a, _rec_b, rec_amt, _rec_file, rec_bank in bucket:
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
        direction: Literal["in", "out"] | None = None,
    ) -> tuple[str, str] | None:
        """Eşleşen ters bacak daha önce kaydedildiyse `(orig_file, orig_bank)` döndürür."""
        if not bank_code.startswith("102") or not counter_code.startswith("102"):
            return None
        if tl_amount is None or tl_amount <= Decimal("0.00"):
            return None
        pair = (min(bank_code, counter_code), max(bank_code, counter_code))
        amount_q = quantize_money(abs(tl_amount))
        for delta in range(-VIRMAN_DAY_TOLERANCE, VIRMAN_DAY_TOLERANCE + 1):
            bucket = self._by_pair_date.get((pair[0], pair[1], txn_date + timedelta(days=delta)))
            if not bucket:
                continue
            for rec_amt, rec_file, rec_bank, rec_dir in bucket:
                if rec_bank == bank_code:
                    continue
                if direction is not None and rec_dir is not None and rec_dir == direction:
                    continue
                if abs(amount_q - rec_amt) <= FX_TL_TOLERANCE:
                    return rec_file, rec_bank
        self._by_pair_date[(pair[0], pair[1], txn_date)].append(
            (amount_q, source_file, bank_code, direction)
        )
        other_bank = pair[1] if pair[0] == bank_code else pair[0]
        self._by_bank_date[(other_bank, txn_date)].append(
            (pair[0], pair[1], amount_q, source_file, bank_code)
        )
        return None

    def find_fx_spread_match(
        self,
        *,
        txn_date: date,
        bank_code: str,
        counter_code: str,
        tl_amount: Decimal | None,
        direction: Literal["in", "out"] | None = None,
    ) -> tuple[str, str, Decimal, Decimal] | None:
        """`0.05 < |ΔTL| <= 3%` aralığındaki karşı 102 bacağını (kur farkı uyarısı için) bulur."""
        if not bank_code.startswith("102") or not counter_code.startswith("102"):
            return None
        if tl_amount is None or tl_amount <= Decimal("0.00"):
            return None
        pair = (min(bank_code, counter_code), max(bank_code, counter_code))
        amount_q = quantize_money(abs(tl_amount))
        for delta in range(-VIRMAN_DAY_TOLERANCE, VIRMAN_DAY_TOLERANCE + 1):
            bucket = self._by_pair_date.get((pair[0], pair[1], txn_date + timedelta(days=delta)))
            if not bucket:
                continue
            for rec_amt, rec_file, rec_bank, rec_dir in bucket:
                if rec_bank == bank_code:
                    continue
                if direction is not None and rec_dir is not None and rec_dir == direction:
                    continue
                diff = abs(amount_q - rec_amt)
                max_spread = max(amount_q, rec_amt) * FX_LEDGER_REL_TOLERANCE
                if FX_TL_TOLERANCE < diff <= max_spread:
                    return rec_file, rec_bank, rec_amt, quantize_money(diff)
        return None


def _format_money_tr(amount: Decimal) -> str:
    formatted = f"{quantize_money(abs(amount)):,.2f}"
    return formatted.replace(",", "_").replace(".", ",").replace("_", ".")


def _sum_group_tl(group_rows: Sequence[StatementRow]) -> Decimal | None:
    total = Decimal("0.00")
    for row in group_rows:
        tl_val = resolve_row_tl_amount(row)
        if tl_val is None or tl_val <= Decimal("0.00"):
            return None
        total += tl_val
    return quantize_money(total)


def _lookup_unique_group_account(
    *,
    bank_account_code: str,
    txn_date: date,
    direction: Literal["in", "out"],
    currency: str,
    total_amount: Decimal,
    total_tl: Decimal | None,
    cross_statement_index: CrossStatementIndex | None,
    booked_ledger: BookedLedgerIndex | None,
) -> str | None:
    cross_code: str | None = None
    if cross_statement_index is not None:
        leg = cross_statement_index.find_group_counter_leg(
            bank_account_code,
            txn_date=txn_date,
            direction=direction,
            currency=currency,
            total_amount=total_amount,
            total_tl=total_tl,
        )
        cross_code = leg.bank_code if leg is not None else None
    ledger_code: str | None = None
    if booked_ledger is not None and total_tl is not None:
        ledger_code = booked_ledger.find_group_total_counter_account(
            bank_account_code,
            txn_date=txn_date,
            direction=direction,
            total_tl=total_tl,
        )
    if cross_code and ledger_code and cross_code != ledger_code:
        return None
    return cross_code or ledger_code


def resolve_group_sum_matches(
    decisions: list[tuple[StatementRow, MatchDecision]],
    bank_account_code: str,
    *,
    chart: ChartOfAccounts | None = None,
    own_company_name: str = "",
    cross_statement_index: CrossStatementIndex | None = None,
    booked_ledger: BookedLedgerIndex | None = None,
) -> list[tuple[StatementRow, MatchDecision]]:
    """Aynı gün/yön/döviz/kök eşleşmemiş satırları grup toplamıyla 0 LLM olarak bağlar."""
    if cross_statement_index is None and booked_ledger is None:
        return decisions
    groups: dict[tuple[date, Literal["in", "out"], str, str], list[int]] = defaultdict(list)
    for idx, (row, dec) in enumerate(decisions):
        if dec.source != "unmatched" and dec.account_code != UNMATCHED_FALLBACK_CODE:
            continue
        raw_key = row.counterparty or row.sanitized_description or row.description
        norm_key = normalize_matching_key(raw_key, own_company_name=own_company_name)
        if not norm_key:
            continue
        curr = (row.currency or "TRY").upper()
        groups[(row.txn_date, row.direction, curr, norm_key)].append(idx)

    updated = list(decisions)
    for (txn_date, direction, curr, _norm_key), indices in groups.items():
        if len(indices) < 2:
            continue
        group_rows = [updated[i][0] for i in indices]
        total_amount = quantize_money(sum((r.abs_amount for r in group_rows), Decimal("0.00")))
        total_tl = _sum_group_tl(group_rows)
        counter_code = _lookup_unique_group_account(
            bank_account_code=bank_account_code,
            txn_date=txn_date,
            direction=direction,
            currency=curr,
            total_amount=total_amount,
            total_tl=total_tl,
            cross_statement_index=cross_statement_index,
            booked_ledger=booked_ledger,
        )
        if not counter_code:
            continue
        account_name = chart.name_of(counter_code) if chart is not None else ""
        note = (
            f"Aynı gün grup toplamı eşleşmesi "
            f"({len(indices)} parça = {_format_money_tr(total_amount)} {curr})"
        )
        for i in indices:
            row, _old_dec = updated[i]
            updated[i] = (
                row,
                MatchDecision(
                    account_code=counter_code,
                    account_name=account_name,
                    source="rule",
                    confidence=0.82,
                    reason=note,
                    review_required=True,
                    rule_id="group_sum_match",
                ),
            )
    return updated
