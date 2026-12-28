"""Uçtan uca ekstre işleme hattı (`accounts_cache.json` + rapor sonrası `mark_file_ingested`)."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

from bank2luca.booked_ledger import PRIOR_OUTPUT_BOOKED_REASON, BookedLedgerIndex
from bank2luca.chart import ChartOfAccounts
from bank2luca.llm_client import OllamaClient
from bank2luca.llm_guards import validate_post_llm_decision, violates_cari_name_match
from bank2luca.luca_writer import (
    MAX_ROWS_PER_SHEET,
    build_voucher_lines_with_stats,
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
    load_effective_rules_and_virman_tags,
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
from bank2luca.statement_parser import (
    _build_statement_row,
    _direction_from_ba_flag,
    _resolve_amount_and_direction,
    apply_bank_currency_fallback,
    check_running_balance_continuity,
    parse_statement_file,
    parse_statement_file_with_warnings,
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
_ = (
    _build_statement_row,
    _direction_from_ba_flag,
    _resolve_amount_and_direction,
    build_clean_description,
    extract_exchange_rate,
    extract_fx_exchange_details,
    extract_own_company_name,
)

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


def _reject_self_account(
    decision: MatchDecision | None,
    bank_account_code: str,
) -> MatchDecision | None:
    if (
        decision is not None
        and bank_account_code
        and decision.account_code != UNMATCHED_FALLBACK_CODE
        and decision.account_code.strip() == bank_account_code.strip()
    ):
        return None
    return decision


def _match_toml_rule(
    row: StatementRow,
    rules_engine: RulesEngine,
    chart: ChartOfAccounts,
    memory: MemoryStore,
    bank_account_code: str,
) -> tuple[MatchDecision | None, MatchDecision | None]:
    cand_rule = rules_engine.match(
        row,
        chart=chart,
        bank_account_code=bank_account_code,
        memory=memory,
    )
    if cand_rule is None or cand_rule.account_code in chart.closed_codes:
        return None, None
    if cand_rule.source == "unmatched":
        return None, cand_rule
    if _reject_self_account(cand_rule, bank_account_code) is None:
        return None, None
    return cand_rule, None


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
    local_virman_tags: Sequence[str] = (),
) -> MatchDecision:
    self_virman = match_self_company_virman(
        row,
        chart,
        own_company_name=own_company_name,
        bank_account_code=bank_account_code,
        opposite_102_code=opposite_102_code,
        local_virman_tags=local_virman_tags,
    )
    if self_virman is not None:
        return _apply_fx_decision_rules(row, self_virman, chart, tcmb_info=tcmb_info)

    unresolved_rule_fallback: MatchDecision | None = None
    decision = _reject_self_account(
        match_generic_accounting_rule(
            row,
            chart,
            bank_account_code=bank_account_code,
            opposite_102_code=opposite_102_code,
            memory=memory,
        ),
        bank_account_code,
    )
    if decision is None:
        decision, unresolved_rule_fallback = _match_toml_rule(
            row, rules_engine, chart, memory, bank_account_code
        )
    if decision is None:
        excluded_mem = chart.closed_codes | ({bank_account_code} if bank_account_code else set())
        decision = _reject_self_account(
            _pick_chart_or_memory(
                row, memory, chart, excluded_mem, own_company_name=own_company_name
            ),
            bank_account_code,
        )
    if decision is None:
        base_unmatched = unresolved_rule_fallback or MatchDecision(
            account_code=UNMATCHED_FALLBACK_CODE,
            source="unmatched",
            confidence=0.0,
            reason="Eşleşen kural, hafıza kaydı veya LLM önerisi bulunamadı",
            review_required=True,
        )
        if llm_client is not None:
            return _try_llm_for_unmatched(
                row,
                base_unmatched,
                chart,
                llm_client,
                tcmb_info=tcmb_info,
                own_company_name=own_company_name,
                bank_account_code=bank_account_code,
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
    local_virman_tags: Sequence[str] = (),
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
                local_virman_tags=local_virman_tags,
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
                direction=row.direction,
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
            continue
        spread = (
            registry.find_fx_spread_match(
                txn_date=row.txn_date,
                bank_code=bank_account_code,
                counter_code=decision.account_code,
                tl_amount=tl_val,
                direction=row.direction,
            )
            if registry is not None and decision.account_code.startswith("102")
            else None
        )
        if spread is not None:
            orig_file, orig_bank, orig_tl, diff_tl = spread
            note = (
                f"Döviz virman kur farkı (muhtemel 646/656 kontrolü): {diff_tl:.2f} TL "
                f"({tl_val:.2f} TL ↔ {orig_tl:.2f} TL, karşı bacak: {orig_file} / {orig_bank})"
            )
            flagged = MatchDecision(
                account_code=decision.account_code,
                account_name=decision.account_name,
                source=decision.source,
                confidence=decision.confidence,
                reason=_append_note(decision.reason, note),
                review_required=True,
                rule_id=decision.rule_id,
            )
            voucher_items.append((row, flagged))
            review_items.append((row, flagged))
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
        rows, parse_warnings = parse_statement_file_with_warnings(statement_path, profile)
        warnings.extend(parse_warnings)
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
) -> tuple[list[StatementRow], list[tuple[StatementRow, MatchDecision]], dict[int, str]]:
    if booked_ledger is None or include_booked:
        return rows, [], {}
    matched_map, ambiguous_map = booked_ledger.resolve_booked_matches(bank_account_code, rows)
    pending: list[StatementRow] = []
    booked_decisions: list[tuple[StatementRow, MatchDecision]] = []
    ambiguous_reasons: dict[int, str] = {}
    for idx, row in enumerate(rows):
        hit = matched_map.get(idx)
        if hit is None:
            pending.append(row)
            if idx in ambiguous_map:
                ambiguous_reasons[row.row_index] = ambiguous_map[idx]
            continue
        label = f"Fiş No: {hit.entry_no}" if hit.entry_no else hit.source_file
        prefix = PRIOR_OUTPUT_BOOKED_REASON if hit.is_prior_output else "Güncel defterde mevcut"
        base_reason = f"{prefix} — atlandı ({label})"
        tie_note = ambiguous_map.get(idx)
        booked_decisions.append(
            (
                row,
                MatchDecision(
                    account_code=bank_account_code,
                    account_name="",
                    source="booked",
                    confidence=1.0,
                    reason=_append_note(base_reason, tie_note) if tie_note else base_reason,
                    review_required=tie_note is not None,
                    rule_id="booked_ledger",
                ),
            )
        )
    return pending, booked_decisions, ambiguous_reasons


def _apply_ambiguous_booked_flags(
    decisions: list[tuple[StatementRow, MatchDecision]],
    ambiguous_reasons: dict[int, str],
) -> list[tuple[StatementRow, MatchDecision]]:
    if not ambiguous_reasons:
        return decisions
    updated: list[tuple[StatementRow, MatchDecision]] = []
    for row, decision in decisions:
        note = ambiguous_reasons.get(row.row_index)
        if note is None:
            updated.append((row, decision))
            continue
        updated.append(
            (
                row,
                MatchDecision(
                    account_code=decision.account_code,
                    account_name=decision.account_name,
                    source=decision.source,
                    confidence=decision.confidence,
                    reason=_append_note(decision.reason, note),
                    review_required=True,
                    rule_id=decision.rule_id,
                ),
            )
        )
    return updated


_UNSAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9çğıöşüÇĞİÖŞÜ_-]+")


def _build_output_paths(
    output_dir: Path,
    statement_path: Path,
    run_date: date,
    *,
    bank_account_code: str = "",
    reserved_paths: set[Path] | None = None,
) -> tuple[Path, Path]:
    stem = statement_path.stem
    stamp = run_date.strftime("%Y%m%d")
    luca_path = output_dir / f"{stamp}_{stem}_luca_fis.xlsx"
    review_path = output_dir / f"{stamp}_{stem}_inceleme_raporu.xlsx"
    has_collision = reserved_paths is not None and (
        luca_path in reserved_paths or review_path in reserved_paths
    )
    if has_collision and reserved_paths is not None:
        slug = _UNSAFE_SLUG_RE.sub("_", bank_account_code.strip()).strip("_") or "alt"
        candidate_luca = output_dir / f"{stamp}_{stem}_{slug}_luca_fis.xlsx"
        candidate_review = output_dir / f"{stamp}_{stem}_{slug}_inceleme_raporu.xlsx"
        counter = 2
        while candidate_luca in reserved_paths or candidate_review in reserved_paths:
            candidate_luca = output_dir / f"{stamp}_{stem}_{slug}_{counter}_luca_fis.xlsx"
            candidate_review = output_dir / f"{stamp}_{stem}_{slug}_{counter}_inceleme_raporu.xlsx"
            counter += 1
        luca_path, review_path = candidate_luca, candidate_review
    if reserved_paths is not None:
        reserved_paths.add(luca_path)
        reserved_paths.add(review_path)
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


def _prepare_pipeline_context(
    statement_path: Path,
    profile: ProfileConfig,
    workspace: WorkspacePaths,
    clean_bank_code: str,
    *,
    chart_path: Path | None,
    chart: ChartOfAccounts | None,
    preloaded_rows: list[StatementRow] | None,
    preloaded_warnings: Sequence[str],
    dry_run: bool,
    tcmb_client: TcmbRateClient | None,
) -> tuple[ChartOfAccounts, list[StatementRow], dict[int, TcmbRateResult], list[str]]:
    active_chart = chart
    if active_chart is None:
        active_chart, _ = load_or_refresh_chart(
            workspace, chart_path=chart_path, persist=not dry_run
        )
    warnings: list[str] = list(preloaded_warnings)
    if len(active_chart) > 0 and not active_chart.is_valid_code(clean_bank_code):
        warnings.append(
            f"Banka hesap kodu hesap planında bulunamadı: {clean_bank_code} (yine de işleniyor)."
        )
    rows = _load_statement_rows_with_currency(
        statement_path,
        profile,
        active_chart,
        clean_bank_code,
        warnings,
        preloaded_rows=preloaded_rows,
    )
    if statement_path.suffix.lower() != ".pdf":
        warnings.extend(check_running_balance_continuity(rows))
    rows, tcmb_map = _enrich_rows_with_tcmb(rows, tcmb_client)
    if tcmb_client is not None and tcmb_client.warning:
        warnings.append(tcmb_client.warning)
    return active_chart, rows, tcmb_map, warnings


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
    reserved_output_paths: set[Path] | None = None,
    effective_rules_bundle: tuple[list, tuple[str, ...]] | None = None,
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
    luca_path, review_path = _build_output_paths(
        out_dir,
        statement_path,
        date.today(),
        bank_account_code=clean_bank_code,
        reserved_paths=reserved_output_paths,
    )

    if (
        not force
        and not dry_run
        and active_memory.is_file_ingested(statement_path, kind="statement")
    ):
        return _skipped_result(
            statement_path, profile.name, clean_bank_code, luca_path, review_path
        )

    active_chart, rows, tcmb_map, warnings = _prepare_pipeline_context(
        statement_path,
        profile,
        workspace,
        clean_bank_code,
        chart_path=chart_path,
        chart=chart,
        preloaded_rows=preloaded_rows,
        preloaded_warnings=preloaded_warnings,
        dry_run=dry_run,
        tcmb_client=tcmb_client,
    )
    pending_rows, booked_decisions, ambiguous_reasons = _partition_booked_rows(
        rows,
        clean_bank_code,
        booked_ledger,
        include_booked=include_booked,
    )
    pending_rows, reversal_decisions = partition_reversal_pairs(
        pending_rows,
        clean_bank_code,
        own_company_name=own_company_name,
    )
    if llm_client is not None:
        llm_client.reset_stats()
    if effective_rules_bundle is not None:
        effective_rules, local_virman_tags = effective_rules_bundle
    else:
        effective_rules, local_virman_tags = load_effective_rules_and_virman_tags(
            workspace.local_rules_path
        )
    rules_engine = RulesEngine(effective_rules)
    decisions = _classify_statement_rows(
        pending_rows,
        rules_engine,
        active_memory,
        active_chart,
        llm_client,
        tcmb_map,
        progress_callback,
        profile_name=profile.name,
        bank_account_code=clean_bank_code,
        own_company_name=own_company_name,
        virman_registry=virman_registry,
        booked_ledger=booked_ledger,
        cross_statement_index=cross_statement_index,
        local_virman_tags=local_virman_tags,
    )
    decisions = _apply_ambiguous_booked_flags(decisions, ambiguous_reasons)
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
        1
        for _, d in [*active_review_items, *booked_decisions]
        if d.review_required or d.source == "unmatched"
    )
    llm_used = sum(1 for _, d in active_review_items if d.source == "llm")
    layer_counts = compute_layer_counts(active_review_items)
    active_count = len(active_review_items)
    fallback_count = layer_counts.get("FALLBACK", 0)
    fallback_rate = (fallback_count / active_count) if active_count else 0.0
    quality_alarm = fallback_count >= QUALITY_ALARM_MIN_COUNT and fallback_rate > QUALITY_ALARM_RATE

    voucher_lines, skipped_zero = build_voucher_lines_with_stats(
        voucher_items,
        bank_account_code=clean_bank_code,
        own_company_name=own_company_name,
    )
    if skipped_zero > 0:
        warnings.append(f"Fişe yazılmayan sıfır tutarlı satır sayısı: {skipped_zero}.")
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
