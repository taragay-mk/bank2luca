"""Uçtan uca ekstre işleme hattı (`accounts_cache.json` + rapor sonrası `mark_file_ingested`)."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from bank2luca.bank_registry import find_bank_keys_in_text, strip_intermediary_bank_names
from bank2luca.booked_ledger import BookedEntry, BookedLedgerIndex, load_prior_luca_outputs
from bank2luca.chart import ChartOfAccounts, is_closed_account
from bank2luca.llm_client import OllamaClient
from bank2luca.luca_writer import (
    MAX_ROWS_PER_SHEET,
    build_voucher_lines,
    chunk_voucher_lines,
    is_fx_exchange_row,
    quantize_money,
    validate_voucher_balance,
    write_luca_workbook,
    write_review_report,
)
from bank2luca.memory import MemoryStore
from bank2luca.models import (
    UNMATCHED_FALLBACK_CODE,
    MatchDecision,
    PipelineResult,
    ProfileConfig,
    StatementRow,
)
from bank2luca.normalization import extract_core_company_tokens, extract_distinctive_tokens
from bank2luca.pdf_reader import read_pdf_statement
from bank2luca.rules_engine import (
    RulesEngine,
    extract_akpos_ks_amount,
    is_akpos_row,
    is_bank_fee_description,
    is_bank_refund_description,
    is_fee_reversal_description,
    is_forbidden_personnel_770,
    is_fx_deal_description,
    is_loan_installment_or_penalty_description,
    is_masked_card_payment_description,
    is_self_company_virman_text,
    match_generic_accounting_rule,
    match_self_company_virman,
    resolve_akpos_accounts,
)
from bank2luca.sanitizer import (
    build_clean_description,
    extract_exchange_rate,
    extract_fx_exchange_details,
    extract_own_company_name,
    normalize_matching_key,
)
from bank2luca.tabular import (
    clean_reference,
    find_header_row,
    fold_turkish,
    map_header_indices,
    parse_date,
    parse_turkish_decimal,
    read_tabular_rows,
)
from bank2luca.tcmb import TcmbRateClient, TcmbRateResult
from bank2luca.workspace import WorkspacePaths

VIRMAN_AMOUNT_TOLERANCE = Decimal("0.05")
VIRMAN_DAY_TOLERANCE = 3  # ±1 iş günü (hafta sonu dahil)
REVERSAL_PREFIX_RE = re.compile(
    r"^\s*(?:ters\s+i[şs]lem|iptal(?:\s+i[şs]lemi)?)\s*[-:]?\s*",
    re.IGNORECASE,
)
QUALITY_ALARM_RATE = 0.03
QUALITY_ALARM_MIN_COUNT = 2


def _strip_reversal_prefix(text: str) -> str:
    return REVERSAL_PREFIX_RE.sub("", text or "").strip()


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
        row_tl = (
            quantize_money(row.tl_amount)
            if row.tl_amount is not None and row.tl_amount > 0
            else (
                quantize_money(row.abs_amount * row.exchange_rate)
                if row_curr != "TRY" and row.exchange_rate is not None and row.exchange_rate > 0
                else (row_amt if row_curr == "TRY" else None)
            )
        )
        matches: list[CrossStatementEntry] = []
        for entry in self._entries:
            if entry.bank_code == clean_bank or entry.direction != opposite_dir:
                continue
            if abs((row.txn_date - entry.txn_date).days) > VIRMAN_DAY_TOLERANCE:
                continue
            target_amt = row_amt if entry.currency == row_curr else row_tl
            if target_amt is None:
                continue
            if entry.currency != row_curr and entry.currency != "TRY":
                continue
            if abs(entry.amount - target_amt) <= VIRMAN_AMOUNT_TOLERANCE:
                matches.append(entry)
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
        tl_amount: Decimal,
    ) -> str | None:
        """Diğer ekstrelerde aynı tarih (±1 iş günü) ve tutarda kayıtlı karşı `102.*` bulur."""
        amount_q = quantize_money(abs(tl_amount))
        matches: set[str] = set()
        for rec_date, rec_a, rec_b, rec_amt, _rec_file, rec_bank in self._records:
            if rec_bank == bank_code or bank_code not in (rec_a, rec_b):
                continue
            if abs((txn_date - rec_date).days) > VIRMAN_DAY_TOLERANCE:
                continue
            if abs(amount_q - rec_amt) <= VIRMAN_AMOUNT_TOLERANCE:
                matches.add(rec_bank)
        return next(iter(matches)) if len(matches) == 1 else None

    def check_and_register(
        self,
        *,
        txn_date: date,
        bank_code: str,
        counter_code: str,
        tl_amount: Decimal,
        source_file: str,
    ) -> tuple[str, str] | None:
        """Eşleşen ters bacak daha önce kaydedildiyse `(orig_file, orig_bank)` döndürür."""
        if not bank_code.startswith("102") or not counter_code.startswith("102"):
            return None
        pair = (min(bank_code, counter_code), max(bank_code, counter_code))
        amount_q = quantize_money(abs(tl_amount))
        for rec_date, rec_a, rec_b, rec_amt, rec_file, rec_bank in self._records:
            if (rec_a, rec_b) != pair or rec_bank == bank_code:
                continue
            if abs((txn_date - rec_date).days) > VIRMAN_DAY_TOLERANCE:
                continue
            if abs(amount_q - rec_amt) <= VIRMAN_AMOUNT_TOLERANCE:
                return rec_file, rec_bank
        self._records.append((txn_date, pair[0], pair[1], amount_q, source_file, bank_code))
        return None


def load_or_refresh_chart(
    workspace: WorkspacePaths,
    chart_path: Path | None = None,
    *,
    persist: bool = True,
) -> tuple[ChartOfAccounts, bool]:
    """Hesap planını dosyadan yükleyip isteğe bağlı önbelleğe yazar veya önbellekten okur."""
    if chart_path is not None and chart_path.is_file():
        chart = ChartOfAccounts.from_file(chart_path)
        if persist:
            chart.save_cache(workspace.accounts_cache_path)
        return chart, True
    if workspace.accounts_cache_path.is_file():
        return ChartOfAccounts.load_cache(workspace.accounts_cache_path), False
    return ChartOfAccounts(), False


def compute_layer_counts(decisions: Sequence[tuple[StatementRow, MatchDecision]]) -> dict[str, int]:
    """Karar kaynaklarını `CACHE`/`RULE`/`CHART`/`LLM`/`FALLBACK` sayaçlarına ayırır."""
    counts = {"CACHE": 0, "RULE": 0, "CHART": 0, "LLM": 0, "FALLBACK": 0}
    source_map = {
        "memory": "CACHE",
        "rule": "RULE",
        "chart": "CHART",
        "llm": "LLM",
        "unmatched": "FALLBACK",
    }
    for _, decision in decisions:
        if decision.source in ("booked", "reversal_pair"):
            continue
        key = source_map.get(decision.source, "FALLBACK")
        counts[key] += 1
    return counts


def _cell_at(row: Sequence[Any], idx: int | None) -> Any:
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _direction_from_ba_flag(raw_flag: Any) -> str | None:
    """Banka ekstresi B/A sütununu muhasebe yönüne çevirir.

    Banka ekstresinde:
    - 'A' (Alacak = hesaba para girişi) -> 'in' (102 Borç)
    - 'B' (Borç = hesaptan para çıkışı) -> 'out' (102 Alacak)
    """
    if raw_flag is None:
        return None
    token = str(raw_flag).strip().upper()
    if not token:
        return None
    if token in ("A", "ALACAK", "C", "CREDIT", "GIRIS", "GİRİŞ", "+"):
        return "in"
    if token in ("B", "BORC", "BORÇ", "D", "DEBIT", "CIKIS", "ÇIKIŞ", "-"):
        return "out"
    return None


def _resolve_amount_and_direction(
    row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
) -> tuple[Decimal, str] | None:
    if profile.mode == "signed_amount":
        amount = parse_turkish_decimal(_cell_at(row, mapping.get("amount")))
        if amount is None or amount == Decimal("0"):
            return None
        ba_direction = _direction_from_ba_flag(_cell_at(row, mapping.get("direction")))
        if ba_direction is not None:
            return abs(amount), ba_direction
        is_positive = amount > 0
        is_inflow = is_positive if profile.positive_is_inflow else not is_positive
        return abs(amount), ("in" if is_inflow else "out")

    debit = parse_turkish_decimal(_cell_at(row, mapping.get("debit")), Decimal("0")) or Decimal("0")
    credit = parse_turkish_decimal(_cell_at(row, mapping.get("credit")), Decimal("0")) or Decimal(
        "0"
    )
    if debit == 0 and credit == 0:
        return None
    if debit != 0 and credit == 0:
        return abs(debit), ("in" if profile.debit_is_inflow else "out")
    if credit != 0 and debit == 0:
        return abs(credit), ("out" if profile.debit_is_inflow else "in")
    net = debit - credit
    if net == 0:
        return None
    is_inflow = (net > 0) if profile.debit_is_inflow else (net < 0)
    return abs(net), ("in" if is_inflow else "out")


def parse_statement_file(path: Path, profile: ProfileConfig) -> list[StatementRow]:
    """CSV, XLSX veya dijital PDF ekstresini `StatementRow` listesine çevirir."""
    if path.suffix.lower() == ".pdf":
        return read_pdf_statement(path).rows
    raw_rows = read_tabular_rows(path, encoding=profile.encoding, delimiter=profile.delimiter)
    if profile.skip_rows > 0:
        raw_rows = raw_rows[profile.skip_rows :]

    alias_groups = [
        profile.columns.get("date", ("tarih", "date")),
        profile.columns.get("description", ("aciklama", "description")),
    ]
    if profile.mode == "signed_amount":
        alias_groups.append(profile.columns.get("amount", ("tutar", "amount")))
    else:
        alias_groups.append(profile.columns.get("debit", ("borc", "debit")))
        alias_groups.append(profile.columns.get("credit", ("alacak", "credit")))

    header_info = find_header_row(raw_rows, alias_groups, min_matches=2)
    if header_info is None:
        raise ValueError(f"Ekstre başlık satırı algılanamadı: {path.name} (profil: {profile.name})")
    header_idx, headers = header_info
    mapping = map_header_indices(headers, profile.columns)
    own_company = extract_own_company_name(raw_rows[:header_idx])

    parsed_rows: list[StatementRow] = []
    for row_num, raw_row in enumerate(raw_rows[header_idx + 1 :], start=1):
        item = _build_statement_row(
            raw_row,
            row_num,
            mapping,
            profile,
            path.name,
            own_company=own_company,
        )
        if item is not None:
            parsed_rows.append(item)
    return parsed_rows


def _build_statement_row(
    raw_row: Sequence[Any],
    row_num: int,
    mapping: dict[str, int],
    profile: ProfileConfig,
    source_name: str,
    own_company: str = "",
) -> StatementRow | None:
    txn_date = parse_date(_cell_at(raw_row, mapping.get("date")), formats=profile.date_formats)
    if txn_date is None:
        return None
    amt_dir = _resolve_amount_and_direction(raw_row, mapping, profile)
    if amt_dir is None:
        return None
    amount, direction = amt_dir
    raw_desc = _cell_at(raw_row, mapping.get("description"))
    description = str(raw_desc).strip() if raw_desc is not None else ""
    raw_counterparty = _cell_at(raw_row, mapping.get("counterparty"))
    explicit_counterparty = str(raw_counterparty).strip() if raw_counterparty is not None else ""
    raw_currency = _cell_at(raw_row, mapping.get("currency"))
    currency = (
        str(raw_currency).strip().upper()
        if raw_currency is not None and str(raw_currency).strip()
        else profile.default_currency
    )
    balance = parse_turkish_decimal(_cell_at(raw_row, mapping.get("balance")))
    reference = clean_reference(_cell_at(raw_row, mapping.get("reference")))
    _, fx_rate = extract_exchange_rate(description)
    extracted_party, sanitized = build_clean_description(
        description,
        own_company=own_company,
        direction=direction,
    )
    counterparty = explicit_counterparty or extracted_party
    fx_details = extract_fx_exchange_details(description)
    tl_amount: Decimal | None = None
    is_fx_deal = fx_details is not None
    if fx_details is not None:
        if fx_details["tl_amount"] is not None:
            tl_amount = fx_details["tl_amount"]
        if fx_details["exchange_rate"] is not None:
            fx_rate = fx_details["exchange_rate"]

    return StatementRow(
        row_index=row_num,
        txn_date=txn_date,
        description=description,
        amount=amount if direction == "in" else -amount,
        direction=direction,  # type: ignore[arg-type]
        reference=reference,
        currency=currency,
        balance=balance,
        counterparty=counterparty,
        sanitized_description=sanitized,
        exchange_rate=fx_rate,
        source_file=source_name,
        tl_amount=tl_amount,
        is_fx_exchange=is_fx_deal,
    )


def _append_note(reason: str, note: str) -> str:
    return f"{reason} | {note}" if reason else note


def _apply_fx_decision_rules(
    row: StatementRow,
    decision: MatchDecision,
    chart: ChartOfAccounts,
    tcmb_info: TcmbRateResult | None = None,
) -> MatchDecision:
    curr = (row.currency or "TRY").upper()
    if curr == "TRY":
        return decision

    code = decision.account_code
    acc_name = decision.account_name or chart.name_of(code)
    reason = decision.reason
    review_required = decision.review_required
    fx_swap = is_fx_exchange_row(row)

    if fx_swap:
        review_required = True
        reason = _append_note(reason, "Döviz alım/satım — karşı ekstre ile çift kayıt kontrolü")
    elif len(chart) > 0 and decision.source != "unmatched" and code != UNMATCHED_FALLBACK_CODE:
        own_curr, own_explicit = chart.account_currency(code)
        is_cari = code.startswith(("120", "320", "335", "336", "159", "340", "195"))
        if not (own_explicit and own_curr == curr):
            sibling = chart.find_fx_sibling_account(code, curr)
            if sibling is not None:
                code = sibling.code
                acc_name = sibling.name
                reason = _append_note(reason, f"Dövizli cari alt hesaba yönlendirildi ({curr})")
            elif is_cari:
                # 5e: Dövizli ekstrede TRY cariye otomatik aktarım yapma.
                code = UNMATCHED_FALLBACK_CODE
                acc_name = ""
                review_required = True
                reason = _append_note(
                    reason,
                    f"İlgili dövizde ({curr}) cari alt hesap bulunamadı — "
                    "TRY cariye otomatik aktarılmadı (Dövizli cari alt hesap bulunamadı)",
                )
            else:
                review_required = True
                reason = _append_note(reason, "Dövizli cari alt hesap bulunamadı")

    has_rate = row.exchange_rate is not None and row.exchange_rate > 0
    has_tl = fx_swap and row.tl_amount is not None and row.tl_amount > 0
    if tcmb_info is not None:
        reason = _append_note(
            reason,
            f"TCMB Döviz Alış ({tcmb_info.bulletin_date.strftime('%d.%m.%Y')}): {tcmb_info.rate}",
        )
    elif not has_rate and not has_tl:
        review_required = True
        reason = _append_note(reason, "Döviz kuru eksik — TL çevrimi yapılamadı")

    return MatchDecision(
        account_code=code,
        account_name=acc_name,
        source=decision.source,
        confidence=decision.confidence,
        reason=reason,
        review_required=review_required,
        rule_id=decision.rule_id,
    )


def _violates_bank_cross_check(
    row: StatementRow,
    account_name: str,
    chart: ChartOfAccounts,
    bank_account_code: str,
) -> bool:
    if not bank_account_code and not row.source_file:
        return False
    stmt_banks = find_bank_keys_in_text(f"{bank_account_code} {chart.name_of(bank_account_code)}")
    if not stmt_banks and row.source_file:
        stmt_banks = find_bank_keys_in_text(row.source_file)
    cand_banks = find_bank_keys_in_text(account_name)
    return bool(stmt_banks and cand_banks and not (stmt_banks & cand_banks))


CARI_STRICT_PREFIXES = ("120", "320", "196", "331", "431", "336", "159")
GENERIC_SECTOR_WORDS = frozenset(
    {
        "lojistik",
        "metalurji",
        "nak",
        "nakliyat",
        "nakliye",
        "insaat",
        "otomotiv",
        "enerji",
        "gida",
        "tekstil",
        "muhendislik",
        "grup",
        "holding",
    }
)


def _violates_cari_name_match(
    row: StatementRow,
    code: str,
    account_name: str,
    own_company_name: str,
) -> bool:
    if not code.startswith(CARI_STRICT_PREFIXES):
        return False
    acc_tokens = extract_distinctive_tokens(strip_intermediary_bank_names(account_name))
    if not acc_tokens:
        return True
    desc_clean = strip_intermediary_bank_names(
        f"{row.counterparty} {row.description} {row.sanitized_description}"
    )
    desc_tokens = extract_distinctive_tokens(desc_clean)
    if own_company_name:
        desc_tokens -= extract_core_company_tokens(own_company_name)
    overlap = (desc_tokens & acc_tokens) - GENERIC_SECTOR_WORDS
    if len(acc_tokens) >= 2:
        return len(overlap) < 2
    return len(overlap) < 1


def _violates_third_party_102_guard(
    row: StatementRow,
    code: str,
    own_company_name: str,
) -> bool:
    if not code.startswith("102") or is_fx_deal_description(row.description):
        return False
    if any(kw in fold_turkish(row.description) for kw in ("virman", "hesap arasi", "kendi hesab")):
        return False
    if not row.counterparty:
        return False
    cp_tokens = extract_core_company_tokens(row.counterparty)
    if not cp_tokens:
        return False
    if not own_company_name:
        return True
    own_tokens = extract_core_company_tokens(own_company_name)
    return bool(own_tokens and len(cp_tokens & own_tokens) / len(cp_tokens) < 0.75)


def _violates_semantic_llm_guard(
    row: StatementRow,
    code: str,
    name: str,
) -> bool:
    desc_low = fold_turkish(row.description)
    if row.direction == "in" and code.startswith(("254", "255", "257")):
        return True
    if row.direction == "out" and code.startswith("190") and "vergi dairesi" in desc_low:
        return True
    if (
        row.direction == "out"
        and code.startswith("780")
        and "vadeli" in desc_low
        and "temdit" in desc_low
    ):
        return True
    if is_fx_deal_description(row.description) and code.startswith(
        ("600", "120", "320", "193", "360")
    ):
        return True
    if is_bank_fee_description(row.description) and (
        code.startswith(("180", "120", "320", "600"))
        or (code.startswith("770") and is_forbidden_personnel_770(name))
    ):
        return True
    if REVERSAL_PREFIX_RE.search(row.description or "") and code.startswith("649"):
        return True
    if (
        row.direction == "in"
        and code.startswith("780")
        and any(w in desc_low for w in ("faiz", "temdit", "vadeli", "repo"))
    ):
        return True
    if (
        row.direction == "out"
        and code.startswith(("120", "320"))
        and is_loan_installment_or_penalty_description(row.description)
    ):
        return True
    if (
        row.direction == "out"
        and code.startswith("102")
        and is_masked_card_payment_description(row.description)
    ):
        return True
    return is_bank_refund_description(row.description) and code.startswith(("300", "400"))


def _validate_post_llm_decision(
    row: StatementRow,
    decision: MatchDecision,
    chart: ChartOfAccounts,
    *,
    own_company_name: str = "",
    bank_account_code: str = "",
) -> MatchDecision | None:
    """LLM önerisini deterministik güvenlik filtrelerinden geçirir; hatalıysa reddeder."""
    code = decision.account_code.strip()
    name = decision.account_name or chart.name_of(code)
    if is_closed_account(name):
        return None
    if len(chart) > 0 and not chart.is_leaf_code(code):
        return None
    if _violates_bank_cross_check(row, name, chart, bank_account_code):
        return None
    if _violates_third_party_102_guard(row, code, own_company_name):
        return None
    if _violates_cari_name_match(row, code, name, own_company_name):
        return None
    if (
        own_company_name
        and is_self_company_virman_text(
            row.description,
            own_company_name,
            row.counterparty,
            chart=chart,
        )
        and code.startswith(("120", "320"))
    ):
        return None
    if _violates_semantic_llm_guard(row, code, name):
        return None
    if (row.currency or "TRY").upper() != "TRY" and code.startswith(("120", "320")):
        acc_curr, acc_explicit = chart.account_currency(code)
        if not (acc_explicit and acc_curr == row.currency.upper()):
            return None
    return decision


def _pick_chart_or_memory(
    row: StatementRow,
    memory: MemoryStore,
    chart: ChartOfAccounts,
    closed_codes: set[str],
    *,
    own_company_name: str = "",
) -> MatchDecision | None:
    query_text = f"{row.counterparty} {row.sanitized_description}".strip() or row.description
    preferred_curr = row.currency if (row.currency or "TRY").upper() != "TRY" else None
    chart_dec = (
        chart.match_counterpart(
            query_text,
            direction=row.direction,
            preferred_currency=preferred_curr,
            own_company_name=own_company_name,
        )
        if len(chart) > 0
        else None
    )
    mem_dec = memory.lookup(
        query_text,
        direction=row.direction,
        excluded_codes=closed_codes,
    )
    # Güçlü CHART karşı taraf eşleşmesi varsa gürültülü CACHE kaydının önüne geçsin.
    if chart_dec is not None and (chart_dec.confidence >= 0.85 or row.counterparty):
        return chart_dec
    if mem_dec is not None:
        return mem_dec
    return chart_dec


def _classify_row(
    row: StatementRow,
    rules_engine: RulesEngine,
    memory: MemoryStore,
    chart: ChartOfAccounts,
    llm_client: OllamaClient | None,
    tcmb_info: TcmbRateResult | None = None,
    bank_account_code: str = "",
    own_company_name: str = "",
    opposite_102_code: str | None = None,
) -> MatchDecision:
    closed_codes = {acc.code for acc in chart.all_accounts() if is_closed_account(acc.name)}
    # 0) Yalnızca kanıtlı (a/b/c) şirket içi virman -> 102.*
    self_virman = match_self_company_virman(
        row,
        chart,
        own_company_name=own_company_name,
        bank_account_code=bank_account_code,
        opposite_102_code=opposite_102_code,
    )
    if self_virman is not None:
        return _apply_fx_decision_rules(row, self_virman, chart, tcmb_info=tcmb_info)

    unresolved_rule_fallback: MatchDecision | None = None
    decision = match_generic_accounting_rule(
        row,
        chart,
        bank_account_code=bank_account_code,
        opposite_102_code=opposite_102_code,
    )
    if decision is None:
        cand_rule = rules_engine.match(row, chart=chart)
        if cand_rule is not None and cand_rule.account_code not in closed_codes:
            if cand_rule.source == "unmatched":
                unresolved_rule_fallback = cand_rule
            else:
                is_self_virman = (
                    bank_account_code
                    and cand_rule.account_code == bank_account_code
                    and cand_rule.rule_id == "kurumsal_virman"
                )
                if not is_self_virman:
                    decision = cand_rule
    if decision is None:
        excluded_mem = closed_codes | ({bank_account_code} if bank_account_code else set())
        decision = _pick_chart_or_memory(
            row,
            memory,
            chart,
            excluded_mem,
            own_company_name=own_company_name,
        )
    if decision is None and llm_client is not None and len(chart) > 0:
        preferred_curr = row.currency if (row.currency or "TRY").upper() != "TRY" else None
        candidates = chart.search(
            f"{row.counterparty} {row.sanitized_description}",
            limit=12,
            preferred_currency=preferred_curr,
        )
        if not candidates:
            candidates = chart.leaf_accounts()[:12]
        llm_dec = llm_client.suggest_account(row, candidates)
        if llm_dec is not None:
            decision = _validate_post_llm_decision(
                row,
                llm_dec,
                chart,
                own_company_name=own_company_name,
                bank_account_code=bank_account_code,
            )
    if decision is None:
        base_unmatched = unresolved_rule_fallback or MatchDecision(
            account_code=UNMATCHED_FALLBACK_CODE,
            source="unmatched",
            confidence=0.0,
            reason="Eşleşen kural, hafıza kaydı veya LLM önerisi bulunamadı",
            review_required=True,
        )
        return _apply_fx_decision_rules(row, base_unmatched, chart, tcmb_info=tcmb_info)
    enriched = MatchDecision(
        account_code=decision.account_code,
        account_name=decision.account_name or chart.name_of(decision.account_code),
        source=decision.source,
        confidence=decision.confidence,
        reason=decision.reason,
        review_required=decision.review_required,
        rule_id=decision.rule_id,
    )
    return _apply_fx_decision_rules(row, enriched, chart, tcmb_info=tcmb_info)


def _enrich_rows_with_tcmb(
    rows: list[StatementRow],
    tcmb_client: TcmbRateClient | None,
) -> tuple[list[StatementRow], dict[int, TcmbRateResult]]:
    """Kuru eksik normal dövizli satırlara TCMB Döviz Alış kurunu uygular."""
    if tcmb_client is None:
        return rows, {}
    updated: list[StatementRow] = []
    rate_map: dict[int, TcmbRateResult] = {}
    for row in rows:
        curr = (row.currency or "TRY").upper()
        needs_rate = (
            curr != "TRY"
            and (row.exchange_rate is None or row.exchange_rate <= 0)
            and (row.tl_amount is None or row.tl_amount <= 0)
        )
        if not needs_rate:
            updated.append(row)
            continue
        tcmb_res = tcmb_client.get_rate(row.txn_date, curr)
        if tcmb_res is None:
            updated.append(row)
            continue
        rate_map[row.row_index] = tcmb_res
        updated.append(replace(row, exchange_rate=tcmb_res.rate))
    return updated, rate_map


def _apply_bank_currency_fallback(
    rows: list[StatementRow],
    bank_currency: str,
) -> tuple[list[StatementRow], int]:
    """Dövizli 102 hesabına bağlı satırlarda eksik/varsayılan TRY'yi mizan dövizine çeker."""
    updated: list[StatementRow] = []
    changed = 0
    for row in rows:
        if (row.currency or "TRY").upper() == "TRY":
            updated.append(replace(row, currency=bank_currency))
            changed += 1
        else:
            updated.append(row)
    return updated, changed


def _match_akpos_rule(
    row: StatementRow,
    profile_name: str,
    memory: MemoryStore,
    chart: ChartOfAccounts,
) -> tuple[StatementRow, MatchDecision] | None:
    if not is_akpos_row(row, profile_name):
        return None
    ks_amount = extract_akpos_ks_amount(row.description)
    needs_comm = ks_amount is not None and ks_amount > 0
    pos_code, comm_code, notes = resolve_akpos_accounts(
        memory,
        chart,
        needs_commission=needs_comm,
    )
    resolved_pos = pos_code or UNMATCHED_FALLBACK_CODE
    review_req = bool(notes)
    reason = f"AKPOS POS tahsilatı (KS:{ks_amount} TL)" if needs_comm else "AKPOS POS tahsilatı"
    if notes:
        reason = _append_note(reason, " / ".join(notes))
    updated_row = replace(
        row,
        commission_amount=ks_amount if needs_comm else None,
        commission_account_code=(comm_code or "") if needs_comm else "",
    )
    decision = MatchDecision(
        account_code=resolved_pos,
        account_name=chart.name_of(resolved_pos),
        source="rule",
        confidence=0.92 if not review_req else 0.70,
        reason=reason,
        review_required=review_req,
        rule_id="akpos_pos_ks" if needs_comm else "akpos_pos",
    )
    return updated_row, decision


def _resolve_opposite_102(
    row: StatementRow,
    bank_account_code: str,
    virman_registry: IntraCompanyTransferRegistry | None,
    booked_ledger: BookedLedgerIndex | None,
    cross_statement_index: CrossStatementIndex | None = None,
) -> CrossStatementEntry | str | None:
    if cross_statement_index is not None:
        leg = cross_statement_index.find_counter_leg(bank_account_code, row)
        if leg is not None:
            return leg
    if virman_registry is not None:
        tl_val = (
            row.tl_amount
            if row.tl_amount is not None and row.tl_amount > 0
            else (
                quantize_money(row.abs_amount * row.exchange_rate)
                if (row.currency or "TRY").upper() != "TRY"
                and row.exchange_rate is not None
                and row.exchange_rate > 0
                else row.abs_amount
            )
        )
        hit = virman_registry.find_opposite_102(
            txn_date=row.txn_date,
            bank_code=bank_account_code,
            tl_amount=tl_val,
        )
        if hit:
            return hit
    if booked_ledger is not None:
        return booked_ledger.find_opposite_102_account(bank_account_code, row)
    return None


def _classify_statement_rows(
    rows: list[StatementRow],
    rules_engine: RulesEngine,
    memory: MemoryStore,
    chart: ChartOfAccounts,
    llm_client: OllamaClient | None,
    tcmb_map: dict[int, TcmbRateResult],
    progress_callback: Callable[[int, int], None] | None,
    profile_name: str = "",
    bank_account_code: str = "",
    own_company_name: str = "",
    virman_registry: IntraCompanyTransferRegistry | None = None,
    booked_ledger: BookedLedgerIndex | None = None,
    cross_statement_index: CrossStatementIndex | None = None,
) -> list[tuple[StatementRow, MatchDecision]]:
    decisions: list[tuple[StatementRow, MatchDecision]] = []
    total_rows = len(rows)
    for idx, row in enumerate(rows, start=1):
        akpos_hit = _match_akpos_rule(row, profile_name, memory, chart)
        if akpos_hit is not None:
            decisions.append(akpos_hit)
        else:
            raw_opp = _resolve_opposite_102(
                row,
                bank_account_code,
                virman_registry,
                booked_ledger,
                cross_statement_index=cross_statement_index,
            )
            opposite_102 = (
                raw_opp.bank_code if isinstance(raw_opp, CrossStatementEntry) else raw_opp
            )
            dec = _classify_row(
                row,
                rules_engine,
                memory,
                chart,
                llm_client,
                tcmb_info=tcmb_map.get(row.row_index),
                bank_account_code=bank_account_code,
                own_company_name=own_company_name,
                opposite_102_code=opposite_102,
            )
            decisions.append((row, dec))
        if progress_callback is not None:
            progress_callback(idx, total_rows)
    return decisions


def _filter_duplicate_virmans(
    decisions: list[tuple[StatementRow, MatchDecision]],
    bank_account_code: str,
    statement_name: str,
    registry: IntraCompanyTransferRegistry | None,
    cross_statement_index: CrossStatementIndex | None = None,
) -> tuple[
    list[tuple[StatementRow, MatchDecision]],
    list[tuple[StatementRow, MatchDecision]],
    int,
]:
    if registry is None and cross_statement_index is None:
        return decisions, decisions, 0
    voucher_items: list[tuple[StatementRow, MatchDecision]] = []
    review_items: list[tuple[StatementRow, MatchDecision]] = []
    skipped = 0
    for row, decision in decisions:
        tl_val = (
            row.tl_amount
            if row.tl_amount is not None and row.tl_amount > 0
            else (
                quantize_money(row.abs_amount * row.exchange_rate)
                if row.currency.upper() != "TRY"
                and row.exchange_rate is not None
                and row.exchange_rate > 0
                else row.abs_amount
            )
        )
        dup: tuple[str, str] | None = None
        if cross_statement_index is not None and decision.account_code.startswith("102"):
            leg = cross_statement_index.find_counter_leg(bank_account_code, row)
            if leg is not None and leg.booked and leg.bank_code == decision.account_code:
                dup = (leg.source_file, leg.bank_code)
        if dup is None and registry is not None:
            dup = registry.check_and_register(
                txn_date=row.txn_date,
                bank_code=bank_account_code,
                counter_code=decision.account_code,
                tl_amount=tl_val,
                source_file=statement_name,
            )
        if dup is not None:
            orig_file, orig_bank = dup
            note = f"Mükerrer şirket içi virman atlandı (karşı bacak: {orig_file} / {orig_bank})"
            updated_dec = MatchDecision(
                account_code=decision.account_code,
                account_name=decision.account_name,
                source=decision.source,
                confidence=decision.confidence,
                reason=_append_note(decision.reason, note),
                review_required=False,
                rule_id=decision.rule_id,
            )
            review_items.append((row, updated_dec))
            skipped += 1
        else:
            voucher_items.append((row, decision))
            review_items.append((row, decision))
    return voucher_items, review_items, skipped


def _resolve_statement_currency(rows: list[StatementRow]) -> str:
    currencies = {(r.currency or "TRY").upper() for r in rows}
    return next(iter(currencies)) if len(currencies) == 1 else "TRY"


def _load_statement_rows_with_currency(
    statement_path: Path,
    profile: ProfileConfig,
    chart: ChartOfAccounts,
    bank_code: str,
    warnings: list[str],
) -> list[StatementRow]:
    if statement_path.suffix.lower() == ".pdf":
        pdf_res = read_pdf_statement(statement_path)
        rows = pdf_res.rows
        warnings.extend(pdf_res.warnings)
    else:
        rows = parse_statement_file(statement_path, profile)
    if len(chart) > 0 and bank_code in chart:
        bank_curr, bank_curr_explicit = chart.account_currency(bank_code)
        if bank_curr_explicit and bank_curr != "TRY":
            rows, inferred_count = _apply_bank_currency_fallback(rows, bank_curr)
            if inferred_count > 0:
                warnings.append(
                    f"{inferred_count} satırın para birimi mizan 102 hesabından {bank_curr} "
                    "olarak güncellendi."
                )
    return rows


def _is_matching_refund_pair(rev_row: StatementRow, orig_row: StatementRow) -> bool:
    if abs((rev_row.txn_date - orig_row.txn_date).days) > 1 or orig_row.direction != "out":
        return False
    if rev_row.counterparty and orig_row.counterparty:
        rev_tokens = extract_distinctive_tokens(rev_row.counterparty)
        orig_tokens = extract_distinctive_tokens(orig_row.counterparty)
        if rev_tokens and orig_tokens and not (rev_tokens & orig_tokens):
            return False
    return True


def _is_matching_reversal_pair(rev_row: StatementRow, orig_row: StatementRow) -> bool:
    if orig_row.direction == rev_row.direction:
        return False
    if abs((rev_row.txn_date - orig_row.txn_date).days) > 1:
        return False
    if quantize_money(orig_row.abs_amount) != quantize_money(rev_row.abs_amount):
        return False
    if (
        rev_row.direction == "in"
        and is_fee_reversal_description(rev_row.description)
        and is_bank_fee_description(orig_row.description)
    ):
        return True
    if rev_row.direction == "in" and is_bank_refund_description(rev_row.description):
        return _is_matching_refund_pair(rev_row, orig_row)
    rev_base_key = normalize_matching_key(_strip_reversal_prefix(rev_row.description))
    orig_key = normalize_matching_key(orig_row.description)
    return bool(rev_base_key and orig_key and rev_base_key == orig_key)


def _partition_reversal_pairs(
    rows: list[StatementRow],
    bank_account_code: str,
) -> tuple[list[StatementRow], list[tuple[StatementRow, MatchDecision]]]:
    """Aynı gün (±1 gün), aynı tutar, zıt yönlü ters işlem/masraf iptal/iade çiftlerini atlar."""
    rev_indices = [
        i
        for i, r in enumerate(rows)
        if REVERSAL_PREFIX_RE.search(r.description or "")
        or (
            r.direction == "in"
            and (
                is_fee_reversal_description(r.description)
                or is_bank_refund_description(r.description)
            )
        )
    ]
    if not rev_indices:
        return rows, []

    paired_map: dict[int, int] = {}
    used_indices: set[int] = set()
    for rev_idx in rev_indices:
        rev_row = rows[rev_idx]
        for orig_idx, orig_row in enumerate(rows):
            if orig_idx == rev_idx or orig_idx in used_indices or orig_idx in rev_indices:
                continue
            if _is_matching_reversal_pair(rev_row, orig_row):
                paired_map[rev_idx] = orig_idx
                paired_map[orig_idx] = rev_idx
                used_indices.add(rev_idx)
                used_indices.add(orig_idx)
                break

    pending: list[StatementRow] = []
    skipped: list[tuple[StatementRow, MatchDecision]] = []
    for idx, row in enumerate(rows):
        if idx in paired_map:
            partner = rows[paired_map[idx]]
            skipped.append(
                (
                    row,
                    MatchDecision(
                        account_code=bank_account_code,
                        account_name="",
                        source="reversal_pair",
                        confidence=1.0,
                        reason=(
                            f"Aynı gün banka içi ters işlem çifti "
                            f"(Satır {row.row_index} ↔ Satır {partner.row_index}, "
                            "net 0,00 TL) — atlandı"
                        ),
                        review_required=False,
                        rule_id="reversal_pair",
                    ),
                )
            )
            continue
        if idx in rev_indices:
            stripped_desc = _strip_reversal_prefix(row.description)
            stripped_clean = _strip_reversal_prefix(row.sanitized_description or stripped_desc)
            pending.append(
                replace(
                    row,
                    description=stripped_desc or row.description,
                    sanitized_description=stripped_clean,
                )
            )
        else:
            pending.append(row)
    return pending, skipped


def _partition_booked_rows(
    rows: list[StatementRow],
    bank_account_code: str,
    booked_ledger: BookedLedgerIndex | None,
    *,
    include_booked: bool,
) -> tuple[list[StatementRow], list[tuple[StatementRow, MatchDecision]]]:
    if booked_ledger is None or include_booked:
        return rows, []
    pending: list[StatementRow] = []
    booked_decisions: list[tuple[StatementRow, MatchDecision]] = []
    for row in rows:
        hit = booked_ledger.consume(bank_account_code, row)
        if hit is None:
            pending.append(row)
            continue
        label = f"Fiş No: {hit.entry_no}" if hit.entry_no else hit.source_file
        booked_decisions.append(
            (
                row,
                MatchDecision(
                    account_code=bank_account_code,
                    account_name="",
                    source="booked",
                    confidence=1.0,
                    reason=f"Güncel defterde mevcut — atlandı ({label})",
                    review_required=False,
                    rule_id="booked_ledger",
                ),
            )
        )
    return pending, booked_decisions


def _build_output_paths(
    output_dir: Path,
    statement_path: Path,
    run_date: date,
) -> tuple[Path, Path]:
    stem = statement_path.stem
    stamp = run_date.strftime("%Y%m%d")
    luca_path = output_dir / f"{stamp}_{stem}_luca_fis.xlsx"
    review_path = output_dir / f"{stamp}_{stem}_inceleme_raporu.xlsx"
    return luca_path, review_path


def run_statement_pipeline(
    statement_path: Path,
    profile: ProfileConfig,
    workspace: WorkspacePaths,
    bank_account_code: str,
    chart_path: Path | None = None,
    output_dir: Path | None = None,
    llm_client: OllamaClient | None = None,
    force: bool = False,
    max_rows_per_sheet: int = MAX_ROWS_PER_SHEET,
    memory: MemoryStore | None = None,
    dry_run: bool = False,
    tcmb_client: TcmbRateClient | None = None,
    progress_callback: Callable[[int, int], None] | None = None,
    virman_registry: IntraCompanyTransferRegistry | None = None,
    own_company_name: str = "",
    persist_memory: bool = True,
    booked_ledger: BookedLedgerIndex | None = None,
    include_booked: bool = False,
    cross_statement_index: CrossStatementIndex | None = None,
) -> PipelineResult:
    """Tek ekstreyi işler; `dry_run=True` iken diske hiçbir dosya yazmaz."""
    start_ts = time.perf_counter()
    clean_bank_code = bank_account_code.strip()
    if not clean_bank_code:
        raise ValueError("bank_account_code boş olamaz.")

    out_dir = output_dir or workspace.output_dir
    if not dry_run:
        workspace.ensure_dirs()
        out_dir.mkdir(parents=True, exist_ok=True)
    active_memory = memory if memory is not None else MemoryStore.load(workspace.memory_path)
    luca_path, review_path = _build_output_paths(out_dir, statement_path, date.today())

    if (
        not force
        and not dry_run
        and active_memory.is_file_ingested(statement_path, kind="statement")
    ):
        return PipelineResult(
            statement_path=statement_path,
            profile_name=profile.name,
            bank_account_code=clean_bank_code,
            luca_output_path=luca_path,
            review_report_path=review_path,
            row_count=0,
            voucher_count=0,
            voucher_line_count=0,
            matched_count=0,
            unmatched_count=0,
            review_count=0,
            total_in=Decimal("0.00"),
            total_out=Decimal("0.00"),
            skipped_already_ingested=True,
            dry_run=False,
        )

    chart, _ = load_or_refresh_chart(workspace, chart_path=chart_path, persist=not dry_run)
    warnings: list[str] = []
    if len(chart) > 0 and not chart.is_valid_code(clean_bank_code):
        warnings.append(
            f"Banka hesap kodu hesap planında bulunamadı: {clean_bank_code} (yine de işleniyor)."
        )

    rows = _load_statement_rows_with_currency(
        statement_path,
        profile,
        chart,
        clean_bank_code,
        warnings,
    )
    rows, tcmb_map = _enrich_rows_with_tcmb(rows, tcmb_client)
    if tcmb_client is not None and tcmb_client.warning:
        warnings.append(tcmb_client.warning)
    pending_rows, reversal_decisions = _partition_reversal_pairs(rows, clean_bank_code)
    pending_rows, booked_decisions = _partition_booked_rows(
        pending_rows,
        clean_bank_code,
        booked_ledger,
        include_booked=include_booked,
    )
    if llm_client is not None:
        llm_client.reset_stats()
    rules_engine = RulesEngine.from_workspace(workspace.local_rules_path)
    decisions = _classify_statement_rows(
        pending_rows,
        rules_engine,
        active_memory,
        chart,
        llm_client,
        tcmb_map,
        progress_callback,
        profile_name=profile.name,
        bank_account_code=clean_bank_code,
        own_company_name=own_company_name,
        virman_registry=virman_registry,
        booked_ledger=booked_ledger,
        cross_statement_index=cross_statement_index,
    )
    if llm_client is not None and llm_client.warning:
        warnings.append(llm_client.warning)

    voucher_items, active_review_items, skipped_virmans = _filter_duplicate_virmans(
        decisions,
        clean_bank_code,
        statement_path.name,
        virman_registry,
        cross_statement_index=cross_statement_index,
    )
    review_items = sorted(
        [*active_review_items, *reversal_decisions, *booked_decisions],
        key=lambda item: item[0].row_index,
    )

    total_in = sum((r.abs_amount for r in rows if r.direction == "in"), Decimal("0.00"))
    total_out = sum((r.abs_amount for r in rows if r.direction == "out"), Decimal("0.00"))
    matched = sum(1 for _, d in active_review_items if d.source != "unmatched")
    unmatched = len(active_review_items) - matched
    review_count = sum(
        1 for _, d in active_review_items if d.review_required or d.source == "unmatched"
    )
    llm_used = sum(1 for _, d in active_review_items if d.source == "llm")
    layer_counts = compute_layer_counts(active_review_items)
    active_count = len(active_review_items)
    fallback_count = layer_counts.get("FALLBACK", 0)
    fallback_rate = (fallback_count / active_count) if active_count else 0.0
    quality_alarm = fallback_count >= QUALITY_ALARM_MIN_COUNT and fallback_rate > QUALITY_ALARM_RATE

    voucher_lines = build_voucher_lines(voucher_items, bank_account_code=clean_bank_code)
    voucher_balance_ok = _check_balance_ok(voucher_lines)
    total_in_tl = sum(
        (line.debit for line in voucher_lines if line.account_code == clean_bank_code),
        Decimal("0.00"),
    )
    total_out_tl = sum(
        (line.credit for line in voucher_lines if line.account_code == clean_bank_code),
        Decimal("0.00"),
    )
    stmt_currency = _resolve_statement_currency(rows)
    llm_calls = llm_client.llm_calls if llm_client is not None else 0
    llm_prompt = llm_client.llm_prompt_tokens if llm_client is not None else 0
    llm_completion = llm_client.llm_completion_tokens if llm_client is not None else 0
    llm_total = llm_client.llm_total_tokens if llm_client is not None else 0
    if dry_run:
        sheet_count = len(chunk_voucher_lines(voucher_lines, max_rows=max_rows_per_sheet))
    else:
        _, sheet_count = write_luca_workbook(
            voucher_lines,
            output_path=luca_path,
            max_rows_per_sheet=max_rows_per_sheet,
        )
        write_review_report(
            items=review_items,
            output_path=review_path,
            statement_name=statement_path.name,
            bank_account_code=clean_bank_code,
            total_in=total_in,
            total_out=total_out,
        )
        # İnceleme raporu başarıyla yazıldıktan sonra dosyayı işlendi olarak işaretle.
        active_memory.mark_file_ingested(
            path=statement_path,
            kind="statement",
            row_count=len(rows),
            notes=f"bank={clean_bank_code};matched={matched};unmatched={unmatched}",
        )
        if persist_memory:
            active_memory.save()

    return PipelineResult(
        statement_path=statement_path,
        profile_name=profile.name,
        bank_account_code=clean_bank_code,
        luca_output_path=luca_path,
        review_report_path=review_path,
        row_count=len(rows),
        voucher_count=sheet_count,
        voucher_line_count=len(voucher_lines),
        matched_count=matched,
        unmatched_count=unmatched,
        review_count=review_count,
        total_in=total_in,
        total_out=total_out,
        llm_used=llm_used,
        warnings=tuple(warnings),
        layer_counts=layer_counts,
        dry_run=dry_run,
        statement_currency=stmt_currency,
        total_in_tl=total_in_tl,
        total_out_tl=total_out_tl,
        elapsed_seconds=round(time.perf_counter() - start_ts, 3),
        llm_calls=llm_calls,
        llm_prompt_tokens=llm_prompt,
        llm_completion_tokens=llm_completion,
        llm_total_tokens=llm_total,
        voucher_balance_ok=voucher_balance_ok,
        skipped_virman_count=skipped_virmans,
        skipped_booked_count=len(booked_decisions),
        skipped_reversal_count=len(reversal_decisions),
        fallback_rate=round(fallback_rate, 4),
        quality_alarm=quality_alarm,
    )


def _check_balance_ok(voucher_lines: list) -> bool:
    try:
        validate_voucher_balance(voucher_lines)
        return True
    except ValueError:
        return False
