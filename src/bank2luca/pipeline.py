"""Uçtan uca ekstre işleme hattı (`accounts_cache.json` + rapor sonrası `mark_file_ingested`)."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from bank2luca.booked_ledger import BookedLedgerIndex
from bank2luca.chart import ChartOfAccounts
from bank2luca.llm_client import OllamaClient
from bank2luca.llm_guards import validate_post_llm_decision, violates_cari_name_match
from bank2luca.luca_writer import (
    MAX_ROWS_PER_SHEET,
    build_voucher_lines,
    chunk_voucher_lines,
    is_fx_exchange_row,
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
    resolve_row_tl_amount,
)
from bank2luca.pdf_reader import read_pdf_statement
from bank2luca.reversal_pairs import partition_reversal_pairs
from bank2luca.rules_engine import (
    RulesEngine,
    extract_akpos_ks_amount,
    is_akpos_row,
    match_generic_accounting_rule,
    match_self_company_virman,
    resolve_akpos_accounts,
)
from bank2luca.sanitizer import (
    build_clean_description,
    extract_exchange_rate,
    extract_fx_exchange_details,
    extract_own_company_name,
)
from bank2luca.tabular import (
    clean_reference,
    find_header_row,
    map_header_indices,
    parse_date,
    parse_turkish_decimal,
    read_tabular_rows,
)
from bank2luca.tcmb import TcmbRateClient, TcmbRateResult
from bank2luca.virman_index import (
    CrossStatementEntry,
    CrossStatementIndex,
    IntraCompanyTransferRegistry,
    build_cross_statement_index,
    resolve_group_sum_matches,
)
from bank2luca.workspace import WorkspacePaths

# Mevcut test/çağrıcı uyumluluğu için yeniden dışa aktarımlar
_validate_post_llm_decision = validate_post_llm_decision
_partition_reversal_pairs = partition_reversal_pairs

__all__ = [
    "CrossStatementEntry",
    "CrossStatementIndex",
    "IntraCompanyTransferRegistry",
    "apply_bank_currency_fallback",
    "build_cross_statement_index",
    "compute_layer_counts",
    "load_or_refresh_chart",
    "parse_statement_file",
    "run_statement_pipeline",
]

QUALITY_ALARM_RATE = 0.03
QUALITY_ALARM_MIN_COUNT = 2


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
    """Banka ekstresi B/A sütununu muhasebe yönüne çevirir (`A` -> `in`, `B` -> `out`)."""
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
    raw_row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
) -> tuple[Decimal, str] | None:
    if profile.mode == "split_columns":
        debit = parse_turkish_decimal(_cell_at(raw_row, mapping.get("debit")), Decimal("0.00"))
        credit = parse_turkish_decimal(_cell_at(raw_row, mapping.get("credit")), Decimal("0.00"))
        assert debit is not None and credit is not None
        if debit > 0 and credit == 0:
            direction = "in" if profile.debit_is_inflow else "out"
            return debit, direction
        if credit > 0 and debit == 0:
            direction = "out" if profile.debit_is_inflow else "in"
            return credit, direction
        return None

    amount = parse_turkish_decimal(_cell_at(raw_row, mapping.get("amount")))
    if amount is None or amount == 0:
        return None
    ba_direction = _direction_from_ba_flag(_cell_at(raw_row, mapping.get("direction")))
    if ba_direction is not None:
        return abs(amount), ba_direction
    if amount > 0:
        return abs(amount), ("in" if profile.positive_is_inflow else "out")
    return abs(amount), ("out" if profile.positive_is_inflow else "in")


def parse_statement_file(path: Path, profile: ProfileConfig) -> list[StatementRow]:
    """Banka ekstresini profile göre normalize `StatementRow` listesine dönüştürür."""
    if path.suffix.lower() == ".pdf":
        return read_pdf_statement(path).rows
    raw_rows = read_tabular_rows(path, encoding=profile.encoding, delimiter=profile.delimiter)
    if profile.skip_rows > 0:
        raw_rows = raw_rows[profile.skip_rows :]
    if not raw_rows:
        return []

    required_groups: list[tuple[str, ...]] = [profile.columns.get("date", ("tarih",))]
    if profile.mode == "split_columns":
        required_groups.append(profile.columns.get("debit", ("borc",)))
        required_groups.append(profile.columns.get("credit", ("alacak",)))
    else:
        required_groups.append(profile.columns.get("amount", ("tutar",)))

    header_info = find_header_row(raw_rows, required_groups, min_matches=2)
    if header_info is None:
        return []
    header_idx, headers = header_info
    mapping = map_header_indices(headers, profile.columns)
    if "date" not in mapping:
        return []

    own_company = extract_own_company_name(raw_rows[:header_idx])
    parsed_rows: list[StatementRow] = []
    for row_num, raw_row in enumerate(raw_rows[header_idx + 1 :], start=1):
        parsed = _build_statement_row(
            raw_row=raw_row,
            mapping=mapping,
            profile=profile,
            row_num=row_num,
            source_name=path.name,
            own_company=own_company,
        )
        if parsed is not None:
            parsed_rows.append(parsed)
    return parsed_rows


def _build_statement_row(
    raw_row: Sequence[Any],
    mapping: dict[str, int],
    profile: ProfileConfig,
    row_num: int,
    source_name: str,
    own_company: str,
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
    if explicit_counterparty.isdigit():
        explicit_counterparty = ""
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
        is_cari = code.startswith(("120", "320", "335", "336", "159", "340", "195"))
        if is_cari:
            own_curr, own_explicit = chart.account_currency(code)
            if not (own_explicit and own_curr == curr):
                sibling = chart.find_fx_sibling_account(code, curr)
                if sibling is not None:
                    code = sibling.code
                    acc_name = sibling.name
                    reason = _append_note(reason, f"Dövizli cari alt hesaba yönlendirildi ({curr})")
                else:
                    code = UNMATCHED_FALLBACK_CODE
                    acc_name = ""
                    review_required = True
                    reason = _append_note(
                        reason,
                        f"İlgili dövizde ({curr}) cari alt hesap bulunamadı — "
                        "TRY cariye otomatik aktarılmadı (Dövizli cari alt hesap bulunamadı)",
                    )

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
        own_company_name=own_company_name,
    )
    if chart_dec is not None and (chart_dec.confidence >= 0.85 or row.counterparty):
        return chart_dec
    if mem_dec is not None:
        if len(chart) > 0:
            mem_name = chart.name_of(mem_dec.account_code)
            if mem_name and violates_cari_name_match(
                row, mem_dec.account_code, mem_name, own_company_name
            ):
                return chart_dec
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
    closed_codes = chart.closed_codes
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
        memory=memory,
    )
    if decision is None:
        cand_rule = rules_engine.match(
            row,
            chart=chart,
            bank_account_code=bank_account_code,
            memory=memory,
        )
        if cand_rule is not None and cand_rule.account_code not in closed_codes:
            if cand_rule.source == "unmatched":
                unresolved_rule_fallback = cand_rule
            elif not (
                bank_account_code
                and cand_rule.account_code == bank_account_code
                and cand_rule.rule_id == "kurumsal_virman"
            ):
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
            decision = validate_post_llm_decision(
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


def apply_bank_currency_fallback(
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
        hit = virman_registry.find_opposite_102(
            txn_date=row.txn_date,
            bank_code=bank_account_code,
            tl_amount=resolve_row_tl_amount(row),
        )
        if hit:
            return hit
    if booked_ledger is not None:
        return booked_ledger.find_opposite_102_account(bank_account_code, row)
    return None


def _try_llm_for_unmatched(
    row: StatementRow,
    current_dec: MatchDecision,
    chart: ChartOfAccounts,
    llm_client: OllamaClient,
    *,
    tcmb_info: TcmbRateResult | None = None,
    own_company_name: str = "",
    bank_account_code: str = "",
) -> MatchDecision:
    if len(chart) == 0:
        return current_dec
    preferred_curr = row.currency if (row.currency or "TRY").upper() != "TRY" else None
    candidates = chart.search(
        f"{row.counterparty} {row.sanitized_description}",
        limit=12,
        preferred_currency=preferred_curr,
    )
    if not candidates:
        candidates = chart.leaf_accounts()[:12]
    llm_dec = llm_client.suggest_account(row, candidates)
    if llm_dec is None:
        return current_dec
    validated = validate_post_llm_decision(
        row,
        llm_dec,
        chart,
        own_company_name=own_company_name,
        bank_account_code=bank_account_code,
    )
    if validated is None:
        return current_dec
    enriched = MatchDecision(
        account_code=validated.account_code,
        account_name=validated.account_name or chart.name_of(validated.account_code),
        source=validated.source,
        confidence=validated.confidence,
        reason=validated.reason,
        review_required=validated.review_required,
        rule_id=validated.rule_id,
    )
    return _apply_fx_decision_rules(row, enriched, chart, tcmb_info=tcmb_info)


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
    # 1) Deterministik geçiş (LLM olmadan)
    for row in rows:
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
                None,
                tcmb_info=tcmb_map.get(row.row_index),
                bank_account_code=bank_account_code,
                own_company_name=own_company_name,
                opposite_102_code=opposite_102,
            )
            decisions.append((row, dec))
    # 2) FAST limiti parçalı transferler: grup toplamını 0 LLM ile çöz
    decisions = resolve_group_sum_matches(
        decisions,
        bank_account_code,
        chart=chart,
        own_company_name=own_company_name,
        cross_statement_index=cross_statement_index,
        booked_ledger=booked_ledger,
    )
    # 3) Kalan eşleşmemiş satırlar için opsiyonel LLM geçişi
    for idx, (row, dec) in enumerate(decisions, start=1):
        if llm_client is not None and (
            dec.source == "unmatched" or dec.account_code == UNMATCHED_FALLBACK_CODE
        ):
            decisions[idx - 1] = (
                row,
                _try_llm_for_unmatched(
                    row,
                    dec,
                    chart,
                    llm_client,
                    tcmb_info=tcmb_map.get(row.row_index),
                    own_company_name=own_company_name,
                    bank_account_code=bank_account_code,
                ),
            )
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
        tl_val = resolve_row_tl_amount(row)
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
    preloaded_rows: list[StatementRow] | None = None,
) -> list[StatementRow]:
    if preloaded_rows is not None:
        return preloaded_rows
    if statement_path.suffix.lower() == ".pdf":
        pdf_res = read_pdf_statement(statement_path)
        rows = pdf_res.rows
        warnings.extend(pdf_res.warnings)
    else:
        rows = parse_statement_file(statement_path, profile)
    if len(chart) > 0 and bank_code in chart:
        bank_curr, bank_curr_explicit = chart.account_currency(bank_code)
        if bank_curr_explicit and bank_curr != "TRY":
            rows, inferred_count = apply_bank_currency_fallback(rows, bank_curr)
            if inferred_count > 0:
                warnings.append(
                    f"{inferred_count} satırın para birimi mizan 102 hesabından {bank_curr} "
                    "olarak güncellendi."
                )
    return rows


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


def _check_balance_ok(voucher_lines: list) -> bool:
    try:
        validate_voucher_balance(voucher_lines)
        return True
    except ValueError:
        return False


def _skipped_result(
    statement_path: Path,
    profile_name: str,
    bank_code: str,
    luca_path: Path,
    review_path: Path,
) -> PipelineResult:
    return PipelineResult(
        statement_path=statement_path,
        profile_name=profile_name,
        bank_account_code=bank_code,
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
    preloaded_rows: list[StatementRow] | None = None,
    preloaded_warnings: Sequence[str] = (),
    chart: ChartOfAccounts | None = None,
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
        return _skipped_result(
            statement_path, profile.name, clean_bank_code, luca_path, review_path
        )

    if chart is None:
        chart, _ = load_or_refresh_chart(workspace, chart_path=chart_path, persist=not dry_run)
    warnings: list[str] = list(preloaded_warnings)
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
        preloaded_rows=preloaded_rows,
    )
    rows, tcmb_map = _enrich_rows_with_tcmb(rows, tcmb_client)
    if tcmb_client is not None and tcmb_client.warning:
        warnings.append(tcmb_client.warning)
    pending_rows, reversal_decisions = partition_reversal_pairs(
        rows,
        clean_bank_code,
        own_company_name=own_company_name,
    )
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

    voucher_lines = build_voucher_lines(
        voucher_items,
        bank_account_code=clean_bank_code,
        own_company_name=own_company_name,
    )
    voucher_balance_ok = _check_balance_ok(voucher_lines)
    total_in_tl = sum(
        (line.debit for line in voucher_lines if line.account_code == clean_bank_code),
        Decimal("0.00"),
    )
    total_out_tl = sum(
        (line.credit for line in voucher_lines if line.account_code == clean_bank_code),
        Decimal("0.00"),
    )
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
        statement_currency=_resolve_statement_currency(rows),
        total_in_tl=total_in_tl,
        total_out_tl=total_out_tl,
        elapsed_seconds=round(time.perf_counter() - start_ts, 3),
        llm_calls=llm_client.llm_calls if llm_client is not None else 0,
        llm_prompt_tokens=llm_client.llm_prompt_tokens if llm_client is not None else 0,
        llm_completion_tokens=llm_client.llm_completion_tokens if llm_client is not None else 0,
        llm_total_tokens=llm_client.llm_total_tokens if llm_client is not None else 0,
        voucher_balance_ok=voucher_balance_ok,
        skipped_virman_count=skipped_virmans,
        skipped_booked_count=len(booked_decisions),
        skipped_reversal_count=len(reversal_decisions),
        fallback_rate=round(fallback_rate, 4),
        quality_alarm=quality_alarm,
    )
