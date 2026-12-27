"""Uçtan uca ekstre işleme hattı (`accounts_cache.json` + rapor sonrası `mark_file_ingested`)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from bank2luca.chart import ChartOfAccounts
from bank2luca.llm_client import OllamaClient
from bank2luca.luca_writer import (
    MAX_ROWS_PER_SHEET,
    build_voucher_lines,
    write_luca_workbook,
    write_review_report,
)
from bank2luca.memory import MemoryStore
from bank2luca.models import MatchDecision, PipelineResult, ProfileConfig, StatementRow
from bank2luca.rules_engine import RulesEngine
from bank2luca.sanitizer import extract_exchange_rate, sanitize_description
from bank2luca.tabular import (
    clean_reference,
    find_header_row,
    map_header_indices,
    parse_date,
    parse_turkish_decimal,
    read_tabular_rows,
)
from bank2luca.workspace import WorkspacePaths

UNMATCHED_FALLBACK_CODE = "999.99.999"


def load_or_refresh_chart(
    workspace: WorkspacePaths,
    chart_path: Path | None = None,
) -> tuple[ChartOfAccounts, bool]:
    """Hesap planını dosyadan yükleyip `accounts_cache.json` içine yazar veya önbellekten okur."""
    if chart_path is not None and chart_path.is_file():
        chart = ChartOfAccounts.from_file(chart_path)
        chart.save_cache(workspace.accounts_cache_path)
        return chart, True
    if workspace.accounts_cache_path.is_file():
        return ChartOfAccounts.load_cache(workspace.accounts_cache_path), False
    return ChartOfAccounts(), False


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
    """Profil tanımına göre CSV veya XLSX banka ekstresini `StatementRow` listesine çevirir."""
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

    parsed_rows: list[StatementRow] = []
    for row_num, raw_row in enumerate(raw_rows[header_idx + 1 :], start=1):
        item = _build_statement_row(raw_row, row_num, mapping, profile, path.name)
        if item is not None:
            parsed_rows.append(item)
    return parsed_rows


def _build_statement_row(
    raw_row: Sequence[Any],
    row_num: int,
    mapping: dict[str, int],
    profile: ProfileConfig,
    source_name: str,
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
    counterparty = str(raw_counterparty).strip() if raw_counterparty is not None else ""
    raw_currency = _cell_at(raw_row, mapping.get("currency"))
    currency = (
        str(raw_currency).strip().upper()
        if raw_currency is not None and str(raw_currency).strip()
        else profile.default_currency
    )
    balance = parse_turkish_decimal(_cell_at(raw_row, mapping.get("balance")))
    reference = clean_reference(_cell_at(raw_row, mapping.get("reference")))
    _, fx_rate = extract_exchange_rate(description)
    sanitized = sanitize_description(description)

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
    )


def _classify_row(
    row: StatementRow,
    rules_engine: RulesEngine,
    memory: MemoryStore,
    chart: ChartOfAccounts,
    llm_client: OllamaClient | None,
) -> MatchDecision:
    decision = rules_engine.match(row)
    if decision is None:
        query_text = f"{row.counterparty} {row.description}".strip()
        decision = memory.lookup(query_text, direction=row.direction)
    if decision is None and llm_client is not None and len(chart) > 0:
        candidates = chart.search(f"{row.counterparty} {row.sanitized_description}", limit=12)
        if not candidates:
            candidates = chart.all_accounts()[:12]
        decision = llm_client.suggest_account(row, candidates)
    if decision is None:
        return MatchDecision(
            account_code=UNMATCHED_FALLBACK_CODE,
            source="unmatched",
            confidence=0.0,
            reason="Eşleşen kural, hafıza kaydı veya LLM önerisi bulunamadı",
            review_required=True,
        )
    acc_name = decision.account_name or chart.name_of(decision.account_code)
    return MatchDecision(
        account_code=decision.account_code,
        account_name=acc_name,
        source=decision.source,
        confidence=decision.confidence,
        reason=decision.reason,
        review_required=decision.review_required,
        rule_id=decision.rule_id,
    )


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
) -> PipelineResult:
    """Tek ekstreyi işler; `write_review_report` sonrası `mark_file_ingested` çağırır."""
    clean_bank_code = bank_account_code.strip()
    if not clean_bank_code:
        raise ValueError("bank_account_code boş olamaz.")

    workspace.ensure_dirs()
    out_dir = output_dir or workspace.output_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    memory = MemoryStore.load(workspace.memory_path)
    luca_path, review_path = _build_output_paths(out_dir, statement_path, date.today())

    if not force and memory.is_file_ingested(statement_path, kind="statement"):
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
        )

    chart, _ = load_or_refresh_chart(workspace, chart_path=chart_path)
    warnings: list[str] = []
    if len(chart) > 0 and not chart.is_valid_code(clean_bank_code):
        warnings.append(
            f"Banka hesap kodu hesap planında bulunamadı: {clean_bank_code} (yine de işleniyor)."
        )

    rows = parse_statement_file(statement_path, profile)
    rules_engine = RulesEngine.from_workspace(workspace.local_rules_path)
    decisions = [(row, _classify_row(row, rules_engine, memory, chart, llm_client)) for row in rows]

    total_in = sum((r.abs_amount for r in rows if r.direction == "in"), Decimal("0.00"))
    total_out = sum((r.abs_amount for r in rows if r.direction == "out"), Decimal("0.00"))
    matched = sum(1 for _, d in decisions if d.source != "unmatched")
    unmatched = len(decisions) - matched
    review_count = sum(1 for _, d in decisions if d.review_required or d.source == "unmatched")
    llm_used = sum(1 for _, d in decisions if d.source == "llm")

    voucher_lines = build_voucher_lines(decisions, bank_account_code=clean_bank_code)
    _, sheet_count = write_luca_workbook(
        voucher_lines,
        output_path=luca_path,
        max_rows_per_sheet=max_rows_per_sheet,
    )
    write_review_report(
        items=decisions,
        output_path=review_path,
        statement_name=statement_path.name,
        bank_account_code=clean_bank_code,
        total_in=total_in,
        total_out=total_out,
    )

    # İnceleme raporu başarıyla yazıldıktan sonra dosyayı işlendi olarak işaretle.
    memory.mark_file_ingested(
        path=statement_path,
        kind="statement",
        row_count=len(rows),
        notes=f"bank={clean_bank_code};matched={matched};unmatched={unmatched}",
    )
    memory.save()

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
    )
