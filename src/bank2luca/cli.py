"""bank2luca komut satırı arayüzü (parametresiz PWD akışı + alt komutlar)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from rich.progress import Progress

from bank2luca import __version__
from bank2luca.assets import list_builtin_profiles
from bank2luca.auto_discover import (
    DiscoveredFiles,
    convert_xls_files,
    detect_statement_profile,
    discover_directory,
)
from bank2luca.booked_ledger import BookedLedgerIndex
from bank2luca.chart import (
    ChartOfAccounts,
    account_matches_bank_tokens,
    extract_statement_bank_cache_key,
    extract_statement_bank_hints,
    is_closed_account,
    match_bank_account_candidates,
)
from bank2luca.cli_render import (
    _format_duration,
    _format_layer_counts,
    _format_summary_amount,
    _print_discovered,
    _print_quality_alarm,
    _rel_display,
    _render_new_102_mappings,
    _render_overall_summary,
    _render_result,
    _render_verification_report,
    console,
)
from bank2luca.company_identity import (
    CompanyIdentity,
    detect_active_company,
    find_foreign_company_statements,
)
from bank2luca.journal_learner import learn_from_journal_file
from bank2luca.llm_client import (
    DEFAULT_OLLAMA_BASE_URL,
    OllamaClient,
    OllamaConfig,
    _is_local_ollama_url,
    ensure_ollama_ready,
    validate_ollama_url,
)
from bank2luca.luca_verifier import verify_luca_workbook
from bank2luca.luca_writer import MAX_ROWS_PER_SHEET
from bank2luca.memory import MemoryStore
from bank2luca.models import PipelineResult
from bank2luca.pdf_reader import (
    PDF_READ_ERRORS,
    PdfBalanceValidationError,
    read_pdf_statement,
)
from bank2luca.pipeline import (
    CrossStatementIndex,
    IntraCompanyTransferRegistry,
    apply_bank_currency_fallback,
    build_cross_statement_index,
    load_or_refresh_chart,
    parse_statement_file_with_warnings,
    run_statement_pipeline,
)
from bank2luca.rules_engine import load_effective_rules_and_virman_tags
from bank2luca.tcmb import DEFAULT_DATE_MODE, VALID_DATE_MODES, TcmbRateClient
from bank2luca.workspace import WorkspacePaths, init_profile_file, load_profile

_ = (
    _format_duration,
    _format_layer_counts,
    _format_summary_amount,
    _print_quality_alarm,
)


def _prompt_bank_account_code(
    default_code: str = "",
    *,
    statement_path: Path | None = None,
    chart: ChartOfAccounts | None = None,
    memory: MemoryStore | None = None,
    newly_learned: list[tuple[str, str, str]] | None = None,
    dry_run: bool = False,
) -> str:
    """Boş girişe izin vermeden veya akıllı/kalıcı `102.*` eşleştirmesiyle banka kodu alır."""
    cleaned_default = default_code.strip()
    if cleaned_default:
        return cleaned_default

    candidates = []
    if statement_path is not None and chart is not None and len(chart) > 0:
        learned_map = memory.bank_map if memory is not None else None
        cache_key = extract_statement_bank_cache_key(statement_path)
        was_known = bool(learned_map and cache_key in learned_map)
        auto_match, candidates = match_bank_account_candidates(
            statement_path,
            chart,
            learned_bank_map=learned_map,
        )
        if auto_match is not None:
            console.print(
                f"[cyan]Otomatik 102 eşleşmesi ({statement_path.name}):[/cyan] "
                f"{auto_match.code} - {auto_match.name}"
            )
            if not was_known and memory is not None:
                memory.learn_bank_account(cache_key, auto_match.code)
                if newly_learned is not None:
                    newly_learned.append((statement_path.name, auto_match.code, auto_match.name))
            return auto_match.code

    if not sys.stdin.isatty():
        raise ValueError(
            "bank_account_code boş olamaz. --bank-account parametresiyle veya profil içinde verin."
        )

    chosen = _prompt_interactive_bank_code(statement_path, candidates)
    if statement_path is not None and memory is not None:
        cache_key = extract_statement_bank_cache_key(statement_path)
        memory.learn_bank_account(cache_key, chosen)
        if newly_learned is not None:
            acc_name = chart.name_of(chosen) if chart is not None else ""
            newly_learned.append((statement_path.name, chosen, acc_name))
    return chosen


def _narrow_menu_candidates(candidates: list, hints: dict) -> list:
    open_cands = [acc for acc in candidates if not is_closed_account(acc.name)]
    if not open_cands:
        return []
    banks = hints.get("banks", set())
    if banks:
        bank_filtered = [acc for acc in open_cands if account_matches_bank_tokens(acc, banks)]
        if bank_filtered:
            open_cands = bank_filtered
    if hints.get("currency_explicit"):
        stmt_curr = hints["currency"]
        curr_filtered = [acc for acc in open_cands if (acc.currency or "TRY").upper() == stmt_curr]
        if curr_filtered:
            open_cands = curr_filtered
    return open_cands


def _prompt_interactive_bank_code(
    statement_path: Path | None,
    candidates: list,
) -> str:
    display_candidates = [acc for acc in candidates if not is_closed_account(acc.name)]
    if statement_path is not None:
        console.print(f"[bold]Ekstre:[/bold] {statement_path.name}")
        hints = extract_statement_bank_hints(statement_path)
        if hints["currency_explicit"]:
            _warn_if_currency_conflict(display_candidates, hints)
        display_candidates = _narrow_menu_candidates(display_candidates, hints)
    if display_candidates:
        console.print("[cyan]Uygun 102.* banka hesapları:[/cyan]")
        for idx, acc in enumerate(display_candidates, start=1):
            label = f"{acc.code} - {acc.name}" if acc.name else acc.code
            curr_tag = (acc.currency or "TRY").upper()
            console.print(f"  [{idx}] {label} [{curr_tag}]")
        console.print("[dim]Listede yoksa doğrudan 102.* kodu yazabilirsiniz.[/dim]")

    prompt_text = (
        "[bold cyan]Seçim numarası veya banka hesap kodu (ör. 102.XX.XXX): [/bold cyan]"
        if display_candidates
        else "[bold cyan]Banka hesap kodu (ör. 102.XX.XXX): [/bold cyan]"
    )
    while True:
        entered = console.input(prompt_text).strip()
        if not entered:
            console.print("[red]Banka hesap kodu boş bırakılamaz.[/red]")
            continue
        if display_candidates and entered.isdigit():
            choice_idx = int(entered)
            if 1 <= choice_idx <= len(display_candidates):
                return display_candidates[choice_idx - 1].code
            console.print("[red]Geçersiz liste numarası.[/red]")
            continue
        return entered


def _warn_if_currency_conflict(candidates: list, hints: dict) -> None:
    stmt_curr = hints["currency"]
    digits = hints["digits"]
    for acc in candidates:
        acc_digits = "".join(ch for ch in f"{acc.code} {acc.name}" if ch.isdigit())
        if any(len(tok) >= 6 and tok in acc_digits for tok in digits) and (
            acc.currency.upper() != stmt_curr
        ):
            console.print(
                f"[yellow]Uyarı: Para birimi çelişkisi — ekstre {stmt_curr}, "
                f"mizan hesabı {acc.code} [{acc.currency.upper()}].[/yellow]"
            )
            return


def _require_bank_account_code(code: str | None) -> str:
    """Komut satırı parametresinden gelen banka hesap kodunun boş olmamasını doğrular."""
    if code is None:
        return ""
    cleaned = code.strip()
    if not cleaned:
        raise ValueError("bank_account_code boş olamaz.")
    return cleaned


def _prepare_llm(args: argparse.Namespace, llm_config: OllamaConfig) -> str | None:
    if getattr(args, "no_llm", False):
        return None
    validated_url = validate_ollama_url(llm_config.base_url, allow_remote=llm_config.allow_remote)
    if not _is_local_ollama_url(validated_url):
        console.print(
            "[yellow]Uyarı (KVKK/GDPR):[/yellow] Uzak Ollama adresi kullanılıyor "
            f"({validated_url}); maskelenmiş açıklama ve aday hesap adları ağa gönderilecek."
        )
    auto_start = not getattr(args, "no_auto_start_ollama", False)
    status = ensure_ollama_ready(llm_config, auto_start=auto_start)
    if status.started_process:
        console.print(f"[cyan]Ollama arka planda başlatıldı (model: {status.model or '-'})[/cyan]")
    if status.warning:
        console.print(f"[yellow]Uyarı:[/yellow] {status.warning}")
    if not status.available:
        return None
    console.print(f"[cyan]Ollama hazır — model: {status.model}[/cyan]")
    return status.model


def _build_ollama_config(args: argparse.Namespace) -> OllamaConfig:
    return OllamaConfig(
        base_url=getattr(args, "ollama_url", DEFAULT_OLLAMA_BASE_URL),
        model=getattr(args, "model", None) or None,
        allow_remote=bool(getattr(args, "allow_remote_llm", False)),
    )


def _build_llm_client(args: argparse.Namespace, own_company_name: str) -> OllamaClient | None:
    llm_config = _build_ollama_config(args)
    selected_model = _prepare_llm(args, llm_config)
    if selected_model is None:
        return None
    return OllamaClient(
        base_url=llm_config.base_url,
        model=selected_model,
        timeout=llm_config.timeout,
        own_company_name=own_company_name,
        num_ctx=llm_config.num_ctx,
        allow_remote=llm_config.allow_remote,
    )


def _build_tcmb_client(
    args: argparse.Namespace,
    workspace: WorkspacePaths,
    *,
    dry_run: bool,
) -> TcmbRateClient | None:
    if getattr(args, "no_tcmb", False):
        return None
    date_mode = getattr(args, "tcmb_date_mode", DEFAULT_DATE_MODE) or DEFAULT_DATE_MODE
    return TcmbRateClient(
        cache_path=workspace.tcmb_cache_path,
        date_mode=date_mode,
        dry_run=dry_run,
    )


def _run_single_auto_statement(
    statement_path: Path,
    workspace: WorkspacePaths,
    chart_path: Path | None,
    configured_bank_code: str,
    llm_client: OllamaClient | None,
    profile_override: str | None = None,
    force: bool = False,
    memory: MemoryStore | None = None,
    dry_run: bool = False,
    chart: ChartOfAccounts | None = None,
    tcmb_client: TcmbRateClient | None = None,
    virman_registry: IntraCompanyTransferRegistry | None = None,
    own_company_name: str = "",
    newly_learned: list[tuple[str, str, str]] | None = None,
    booked_ledger: BookedLedgerIndex | None = None,
    include_booked: bool = False,
    cross_statement_index: CrossStatementIndex | None = None,
    preloaded_rows: list | None = None,
    preloaded_warnings: tuple[str, ...] = (),
    reserved_output_paths: set[Path] | None = None,
    effective_rules_bundle: tuple[list, tuple[str, ...]] | None = None,
) -> PipelineResult:
    """PWD otomatik akışında tek bir banka ekstresini algılayıp işler."""
    profile_name = profile_override or detect_statement_profile(statement_path)
    profile = load_profile(profile_name, workspace=workspace)
    bank_code = configured_bank_code or profile.bank_account_code
    bank_code = _prompt_bank_account_code(
        bank_code,
        statement_path=statement_path,
        chart=chart,
        memory=memory,
        newly_learned=newly_learned,
        dry_run=dry_run,
    )
    return _run_pipeline_with_progress(
        statement_path=statement_path,
        profile=profile,
        workspace=workspace,
        bank_account_code=bank_code,
        chart_path=chart_path,
        chart=chart,
        llm_client=llm_client,
        force=force,
        memory=memory,
        dry_run=dry_run,
        tcmb_client=tcmb_client,
        virman_registry=virman_registry,
        own_company_name=own_company_name,
        persist_memory=False,
        booked_ledger=booked_ledger,
        include_booked=include_booked,
        cross_statement_index=cross_statement_index,
        preloaded_rows=preloaded_rows,
        preloaded_warnings=preloaded_warnings,
        reserved_output_paths=reserved_output_paths,
        effective_rules_bundle=effective_rules_bundle,
    )


def _run_pipeline_with_progress(**kwargs) -> PipelineResult:
    llm_active = kwargs.get("llm_client") is not None
    if not llm_active or not console.is_terminal:
        return run_statement_pipeline(**kwargs)
    stmt_name = kwargs["statement_path"].name
    with Progress(console=console, transient=True) as progress:
        task_id = progress.add_task(f"Sınıflandırılıyor: {stmt_name}", total=1)

        def on_progress(current: int, total: int) -> None:
            progress.update(task_id, total=max(total, 1), completed=current)

        return run_statement_pipeline(**kwargs, progress_callback=on_progress)


def _ingest_journals_for_auto(
    workspace: WorkspacePaths,
    discovered: DiscoveredFiles,
    *,
    dry_run: bool,
    own_company_name: str = "",
    sha_cache: dict[Path, str] | None = None,
    journal_cache: dict[Path, list] | None = None,
) -> MemoryStore:
    memory = MemoryStore.load(workspace.memory_path, sha_cache=sha_cache)
    for journal in discovered.journal_files:
        info = learn_from_journal_file(
            journal,
            memory,
            force=False,
            own_company_name=own_company_name,
            journal_cache=journal_cache,
        )
        if not info["skipped"]:
            tag = "[yellow][DRY-RUN][/yellow] " if dry_run else ""
            console.print(
                f"{tag}[green]Öğrenildi:[/green] {_rel_display(journal, discovered.root)} "
                f"({info['learned']} kayıt)"
            )
    if discovered.journal_files and not dry_run:
        memory.save()
    return memory


def _handle_foreign_statements(
    discovered: DiscoveredFiles,
    identity: CompanyIdentity | None,
    *,
    dry_run: bool,
) -> list[Path] | None:
    foreign = find_foreign_company_statements(discovered.statements, identity)
    if not foreign:
        return discovered.statements
    console.print("[yellow]Uyarı: Farklı şirkete ait görünen dosyalar bulundu:[/yellow]")
    for path, owner in foreign:
        console.print(f"  - {_rel_display(path, discovered.root)} ({owner})")
    foreign_set = {path for path, _ in foreign}
    if dry_run or not sys.stdin.isatty():
        return [s for s in discovered.statements if s not in foreign_set]
    console.print("  [1] Durdur ve kontrol et  [2] Bu dosyaları yoksayıp devam et")
    choice = console.input("[bold cyan]Seçim [1/2]: [/bold cyan]").strip()
    if choice != "2":
        return None
    return [s for s in discovered.statements if s not in foreign_set]


def _parse_pass1_statement(
    stmt: Path,
    workspace: WorkspacePaths,
    chart: ChartOfAccounts,
    memory: MemoryStore,
    configured_code: str,
    profile_override: str | None,
) -> tuple[str, list, tuple[str, ...]] | None:
    p_name = profile_override or detect_statement_profile(stmt)
    prof = load_profile(p_name, workspace=workspace)
    b_code = configured_code or prof.bank_account_code
    if not b_code:
        b_code_hit, _ = match_bank_account_candidates(
            stmt,
            chart,
            learned_bank_map=memory.bank_map,
        )
        b_code = b_code_hit.code if b_code_hit is not None else ""
    if not b_code:
        return None
    stmt_warnings: list[str] = []
    if stmt.suffix.lower() == ".pdf":
        pdf_res = read_pdf_statement(stmt)
        rows = pdf_res.rows
        stmt_warnings.extend(pdf_res.warnings)
    else:
        rows, parse_warnings = parse_statement_file_with_warnings(stmt, prof)
        stmt_warnings.extend(parse_warnings)
    if b_code in chart:
        bank_curr, bank_curr_explicit = chart.account_currency(b_code)
        if bank_curr_explicit and bank_curr != "TRY":
            rows, inferred = apply_bank_currency_fallback(rows, bank_curr)
            if inferred > 0:
                stmt_warnings.append(
                    f"{inferred} satırın para birimi mizan 102 hesabından "
                    f"{bank_curr} olarak güncellendi."
                )
    return b_code, rows, tuple(stmt_warnings)


def _build_auto_cross_index(
    active_statements: list[Path],
    workspace: WorkspacePaths,
    chart: ChartOfAccounts | None,
    memory: MemoryStore,
    configured_code: str,
    profile_override: str | None,
    booked_ledger: BookedLedgerIndex | None,
    *,
    force_flag: bool,
) -> tuple[CrossStatementIndex, dict[Path, tuple[list, tuple[str, ...]]]]:
    pass1_batches: list[tuple[str, list, str]] = []
    parsed_cache: dict[Path, tuple[list, tuple[str, ...]]] = {}
    if chart is not None and len(chart) > 0:
        for stmt in active_statements:
            try:
                parsed = _parse_pass1_statement(
                    stmt,
                    workspace,
                    chart,
                    memory,
                    configured_code,
                    profile_override,
                )
            except (*PDF_READ_ERRORS, KeyError) as exc:
                console.print(
                    f"[yellow]Uyarı:[/yellow] Ön-tarama (çapraz virman indeksi) sırasında "
                    f"atlandı: {stmt.name} ({exc})"
                )
                continue
            if parsed is None:
                continue
            b_code, rows, stmt_warnings = parsed
            parsed_cache[stmt] = (rows, stmt_warnings)
            pass1_batches.append((b_code, rows, stmt.name))
    index = build_cross_statement_index(
        pass1_batches,
        booked_ledger=booked_ledger,
        prior_output_dir=(workspace.output_dir if not force_flag else None),
    )
    return index, parsed_cache


def _load_auto_chart(
    workspace: WorkspacePaths,
    discovered: DiscoveredFiles,
    *,
    dry_run: bool,
) -> tuple[Path | None, ChartOfAccounts | None]:
    chart_path = discovered.charts[0] if discovered.charts else None
    if chart_path is not None:
        chart, _ = load_or_refresh_chart(workspace, chart_path=chart_path, persist=not dry_run)
        tag = "[yellow][DRY-RUN][/yellow] " if dry_run else ""
        label = "Hesap planı yüklendi" if dry_run else "Hesap planı önbelleğe alındı"
        console.print(
            f"{tag}[green]{label}:[/green] "
            f"{_rel_display(chart_path, discovered.root)} ({len(chart)})"
        )
        return chart_path, chart
    if workspace.accounts_cache_path.is_file():
        return None, ChartOfAccounts.load_cache(workspace.accounts_cache_path)
    return None, None


def _process_auto_statements(
    active_statements: list[Path],
    *,
    workspace: WorkspacePaths,
    chart_path: Path | None,
    configured_code: str,
    llm_client: OllamaClient | None,
    profile_override: str | None,
    force_flag: bool,
    memory: MemoryStore,
    dry_run: bool,
    chart: ChartOfAccounts | None,
    tcmb_client: TcmbRateClient | None,
    virman_registry: IntraCompanyTransferRegistry,
    own_company_name: str,
    booked_ledger: BookedLedgerIndex | None,
    include_booked: bool,
    cross_index: CrossStatementIndex,
    parsed_cache: dict[Path, tuple[list | None, tuple[str, ...]]],
    effective_rules_bundle: tuple[list, tuple[str, ...]] | None = None,
) -> tuple[list[PipelineResult], list[tuple[str, str, str]]]:
    newly_learned: list[tuple[str, str, str]] = []
    results: list[PipelineResult] = []
    reserved_output_paths: set[Path] = set()
    for statement in active_statements:
        cached_rows, cached_warnings = parsed_cache.get(statement, (None, ()))
        try:
            result = _run_single_auto_statement(
                statement_path=statement,
                workspace=workspace,
                chart_path=chart_path,
                configured_bank_code=configured_code,
                llm_client=llm_client,
                profile_override=profile_override,
                force=force_flag,
                memory=memory,
                dry_run=dry_run,
                chart=chart,
                tcmb_client=tcmb_client,
                virman_registry=virman_registry,
                own_company_name=own_company_name,
                newly_learned=newly_learned,
                booked_ledger=booked_ledger,
                include_booked=include_booked,
                cross_statement_index=cross_index,
                preloaded_rows=cached_rows,
                preloaded_warnings=cached_warnings,
                reserved_output_paths=reserved_output_paths,
                effective_rules_bundle=effective_rules_bundle,
            )
        except PdfBalanceValidationError as exc:
            console.print(f"[red]PDF Bakiye Hatası ({statement.name}):[/red] {exc}")
            continue
        results.append(result)
        _render_result(result)
    return results, newly_learned


def _cmd_auto(args: argparse.Namespace) -> int:
    dry_run = bool(getattr(args, "dry_run", False))
    workspace = WorkspacePaths.from_root(Path.cwd())
    if not dry_run:
        workspace.ensure_dirs()
    _, xls_notes = convert_xls_files(workspace.root, max_depth=3, dry_run=dry_run)
    for note in xls_notes:
        console.print(f"[cyan]Not:[/cyan] {note}")
    discovered = discover_directory(workspace.root, max_depth=3)
    identity = detect_active_company(discovered)
    own_company_name = identity.name if identity is not None else ""
    _print_discovered(discovered, dry_run=dry_run, company_name=own_company_name)
    active_statements = _handle_foreign_statements(discovered, identity, dry_run=dry_run)
    if active_statements is None:
        console.print("[yellow]İptal edildi.[/yellow]")
        return 1
    chart_path, chart = _load_auto_chart(workspace, discovered, dry_run=dry_run)
    sha_cache: dict[Path, str] = {}
    journal_cache: dict[Path, list] = {}
    muavin_cache: dict[Path, list] = {}
    memory = _ingest_journals_for_auto(
        workspace,
        discovered,
        dry_run=dry_run,
        own_company_name=own_company_name,
        sha_cache=sha_cache,
        journal_cache=journal_cache,
    )
    if not active_statements:
        console.print("[yellow]Çalışma dizininde işlenecek banka ekstresi bulunamadı.[/yellow]")
        if dry_run:
            console.print("[yellow]Dry-run tamamlandı; diske hiçbir dosya yazılmadı.[/yellow]")
        return 0

    configured_code = _require_bank_account_code(getattr(args, "bank_account", None))
    profile_override = (getattr(args, "profile", None) or "").strip() or None
    llm_client = _build_llm_client(args, own_company_name)
    tcmb_client = _build_tcmb_client(args, workspace, dry_run=dry_run)
    include_booked = bool(getattr(args, "include_booked", False))
    force_flag = bool(getattr(args, "force", False))
    prior_output_dir = workspace.output_dir if not force_flag else None
    has_prior_outputs = prior_output_dir is not None and any(
        p.is_file() and not p.name.startswith("~$") for p in prior_output_dir.glob("*_luca*.xlsx")
    )
    booked_ledger = (
        BookedLedgerIndex.from_files(
            journal_files=discovered.journal_files,
            muavin_files=discovered.muavins,
            journal_cache=journal_cache,
            muavin_cache=muavin_cache,
            prior_output_dir=prior_output_dir,
        )
        if (discovered.journal_files or discovered.muavins or has_prior_outputs)
        else None
    )
    effective_rules_bundle = load_effective_rules_and_virman_tags(workspace.local_rules_path)
    virman_registry = IntraCompanyTransferRegistry()
    cross_index, parsed_cache = _build_auto_cross_index(
        active_statements,
        workspace,
        chart,
        memory,
        configured_code,
        profile_override,
        booked_ledger,
        force_flag=force_flag,
    )
    try:
        results, newly_learned = _process_auto_statements(
            active_statements,
            workspace=workspace,
            chart_path=chart_path,
            configured_code=configured_code,
            llm_client=llm_client,
            profile_override=profile_override,
            force_flag=force_flag,
            memory=memory,
            dry_run=dry_run,
            chart=chart,
            tcmb_client=tcmb_client,
            virman_registry=virman_registry,
            own_company_name=own_company_name,
            booked_ledger=booked_ledger,
            include_booked=include_booked,
            cross_index=cross_index,
            parsed_cache=parsed_cache,
            effective_rules_bundle=effective_rules_bundle,
        )
    finally:
        if llm_client is not None:
            llm_client.close()
    if not dry_run:
        memory.save()
    _render_overall_summary(results, dry_run=dry_run)
    _render_new_102_mappings(newly_learned)
    if dry_run:
        console.print("[yellow]Dry-run tamamlandı; diske hiçbir dosya yazılmadı.[/yellow]")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    statement_path = Path(args.statement)
    if not statement_path.is_file():
        console.print(f"[red]Ekstre dosyası bulunamadı:[/red] {statement_path}")
        return 1

    workspace = WorkspacePaths.from_root(Path.cwd())
    dry_run = bool(getattr(args, "dry_run", False))
    if not dry_run:
        workspace.ensure_dirs()
    profile_ref = args.profile or detect_statement_profile(statement_path)
    profile = load_profile(profile_ref, workspace=workspace)
    chart_path = Path(args.chart) if args.chart else None
    chart, _ = load_or_refresh_chart(workspace, chart_path=chart_path, persist=False)
    memory = MemoryStore.load(workspace.memory_path)
    discovered = discover_directory(workspace.root, max_depth=3)
    identity = detect_active_company(discovered)
    own_company_name = identity.name if identity is not None else ""
    newly_learned: list[tuple[str, str, str]] = []
    supplied_code = _require_bank_account_code(args.bank_account)
    bank_code = _prompt_bank_account_code(
        supplied_code or profile.bank_account_code,
        statement_path=statement_path,
        chart=chart if len(chart) > 0 else None,
        memory=memory,
        newly_learned=newly_learned,
        dry_run=dry_run,
    )
    out_dir = Path(args.output) if args.output else None
    llm_client = _build_llm_client(args, own_company_name)

    tcmb_client = _build_tcmb_client(args, workspace, dry_run=dry_run)
    include_booked = bool(getattr(args, "include_booked", False))
    prior_output_dir = workspace.output_dir if not args.force else None
    has_prior_outputs = prior_output_dir is not None and any(
        p.is_file() and not p.name.startswith("~$") for p in prior_output_dir.glob("*_luca*.xlsx")
    )
    booked_ledger = (
        BookedLedgerIndex.from_files(
            journal_files=discovered.journal_files,
            muavin_files=discovered.muavins,
            prior_output_dir=prior_output_dir,
        )
        if (discovered.journal_files or discovered.muavins or has_prior_outputs)
        else None
    )
    cross_index = build_cross_statement_index(
        (),
        booked_ledger=booked_ledger,
        prior_output_dir=(workspace.output_dir if not args.force else None),
    )
    try:
        result = _run_pipeline_with_progress(
            statement_path=statement_path,
            profile=profile,
            workspace=workspace,
            bank_account_code=bank_code,
            chart_path=chart_path,
            chart=chart,
            output_dir=out_dir,
            llm_client=llm_client,
            force=args.force,
            memory=memory,
            dry_run=dry_run,
            tcmb_client=tcmb_client,
            own_company_name=own_company_name,
            persist_memory=False,
            booked_ledger=booked_ledger,
            include_booked=include_booked,
            cross_statement_index=cross_index,
        )
    except PdfBalanceValidationError as exc:
        console.print(f"[red]PDF Bakiye Hatası ({statement_path.name}):[/red] {exc}")
        return 1
    finally:
        if llm_client is not None:
            llm_client.close()
    if not dry_run:
        memory.save()
    _render_result(result)
    _render_new_102_mappings(newly_learned)
    if dry_run:
        console.print("[yellow]Dry-run tamamlandı; diske hiçbir dosya yazılmadı.[/yellow]")
    return 0


def _cmd_learn(args: argparse.Namespace) -> int:
    workspace = WorkspacePaths.from_root(Path.cwd())
    workspace.ensure_dirs()
    memory = MemoryStore.load(workspace.memory_path)
    targets = [Path(p) for p in args.files]
    if not targets:
        discovered = discover_directory(workspace.root, max_depth=3)
        targets = discovered.journal_files
    if not targets:
        console.print("[yellow]Öğrenilecek yevmiye/e-Defter dosyası bulunamadı.[/yellow]")
        return 0

    for target in targets:
        if not target.is_file():
            console.print(f"[red]Dosya bulunamadı:[/red] {target}")
            return 1
        info = learn_from_journal_file(
            target,
            memory=memory,
            bank_prefix=args.bank_prefix,
            force=args.force,
        )
        if info["skipped"]:
            console.print(f"[yellow]Atlandı:[/yellow] {target.name}")
        else:
            console.print(
                f"[green]Öğrenildi:[/green] {target.name} "
                f"({info['entries']} satır, {info['learned']} banka eşleşmesi)"
            )
    memory.save()
    return 0


def _cmd_profile_init(args: argparse.Namespace) -> int:
    workspace = WorkspacePaths.from_root(Path.cwd())
    bank_code = _require_bank_account_code(args.bank_account)
    output_path = Path(args.output) if args.output else None
    target = init_profile_file(
        workspace=workspace,
        profile_name=args.name,
        base_profile=args.base,
        bank_account_code=bank_code,
        output_path=output_path,
    )
    console.print(f"[green]Profil oluşturuldu:[/green] {target}")
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    workspace = WorkspacePaths.from_root(Path.cwd())
    memory = MemoryStore.load(workspace.memory_path)
    target = Path(args.output)
    saved = memory.export_to(target)
    console.print(
        f"[green]Hafıza dışa aktarıldı:[/green] {saved} "
        f"({len(memory.mappings)} eşleşme, {len(memory.ingested_files)} dosya)"
    )
    return 0


def _cmd_import(args: argparse.Namespace) -> int:
    source = Path(args.input)
    if not source.is_file():
        console.print(f"[red]İçe aktarılacak dosya bulunamadı:[/red] {source}")
        return 1
    workspace = WorkspacePaths.from_root(Path.cwd())
    workspace.ensure_dirs()
    memory = MemoryStore.load(workspace.memory_path)
    stats = memory.import_from(source)
    memory.save()
    console.print(
        f"[green]Hafıza birleştirildi:[/green] "
        f"{stats['mappings']} eşleşme, {stats['ingested_files']} yeni dosya kaydı"
    )
    return 0


def _cmd_forget(args: argparse.Namespace) -> int:
    workspace = WorkspacePaths.from_root(Path.cwd())
    memory = MemoryStore.load(workspace.memory_path)
    dry_run = bool(getattr(args, "dry_run", False))
    stats = memory.forget(args.pattern, dry_run=dry_run)
    if not dry_run and (stats["mappings"] or stats["bank_map"]):
        memory.save()
    prefix = "[yellow][DRY-RUN][/yellow] " if dry_run else ""
    console.print(
        f"{prefix}[green]Silinen kayıt:[/green] "
        f"{stats['mappings']} açıklama eşleşmesi, {stats['bank_map']} banka eşleşmesi"
    )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    targets = [Path(p) for p in args.files]
    if not targets:
        workspace = WorkspacePaths.from_root(Path.cwd())
        if workspace.output_dir.is_dir():
            targets = [
                p
                for p in sorted(workspace.output_dir.glob("*_luca*.xlsx"))
                if p.is_file() and not p.name.startswith("~$")
            ]
    if not targets:
        console.print("[yellow]Doğrulanacak Luca fiş XLSX dosyası bulunamadı.[/yellow]")
        return 1

    all_ok = True
    max_rows = int(args.max_rows)
    for target in targets:
        report = verify_luca_workbook(target, max_rows_per_sheet=max_rows)
        _render_verification_report(report)
        if not report.ok:
            all_ok = False
    return 0 if all_ok else 1


def _add_common_run_flags(parser: argparse.ArgumentParser) -> None:
    """Üst seviye ve `run` alt komutunda paylaşılan ortak bayrakları ekler."""
    parser.add_argument(
        "-p",
        "--profile",
        help="Profil adı veya TOML yolu (boşsa her ekstre için otomatik algılanır)",
    )
    parser.add_argument("--no-llm", action="store_true", help="Ollama desteğini devre dışı bırak")
    parser.add_argument(
        "--no-auto-start-ollama",
        action="store_true",
        help="Ollama kapalıysa arka planda otomatik başlatma",
    )
    parser.add_argument(
        "--ollama-url",
        default=DEFAULT_OLLAMA_BASE_URL,
        help="Ollama sunucu adresi (uzak adresler için https:// ve --allow-remote-llm gerekir)",
    )
    parser.add_argument(
        "--allow-remote-llm",
        action="store_true",
        help="Uzak HTTPS Ollama sunucusuna maskelenmiş veri gönderimine açık onay ver",
    )
    parser.add_argument("--model", help="Ollama model adı (boşsa /api/tags ile seçilir)")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Daha önce işlenen dosyayı yeniden işle",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Diske dosya yazmadan keşif ve katman dağılımı önizlemesi yap",
    )
    parser.add_argument(
        "--no-tcmb",
        action="store_true",
        help="TCMB kur sorgusunu devre dışı bırak (tam offline mod)",
    )
    parser.add_argument(
        "--tcmb-date-mode",
        choices=VALID_DATE_MODES,
        default=DEFAULT_DATE_MODE,
        help="TCMB kur tarihi kuralı (varsayılan: prev-business-day)",
    )
    parser.add_argument(
        "--include-booked",
        action="store_true",
        help="Güncel defterde kayıtlı görünen banka hareketlerini de yeniden işle",
    )


def build_parser() -> argparse.ArgumentParser:
    """CLI argüman ayrıştırıcısını oluşturur."""
    parser = argparse.ArgumentParser(
        prog="bank2luca",
        description="Banka ekstrelerini Luca MMP 14 sütunlu MF fişlerine dönüştürür.",
    )
    parser.add_argument("--version", action="version", version=f"bank2luca {__version__}")
    parser.add_argument("--bank-account", help="Varsayılan banka hesap kodu (ör. 102.XX.XXX)")
    _add_common_run_flags(parser)

    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Belirtilen banka ekstresini işle")
    run_p.add_argument("statement", help="Banka ekstresi CSV veya XLSX yolu")
    run_p.add_argument("-b", "--bank-account", help="Banka hesap kodu (ör. 102.XX.XXX)")
    run_p.add_argument("-c", "--chart", help="Hesap planı XLSX/CSV yolu")
    run_p.add_argument("-o", "--output", help="Çıktı klasörü")
    _add_common_run_flags(run_p)

    learn_p = sub.add_parser("learn", help="e-Defter XML veya Luca Yevmiye XLSX'ten öğren")
    learn_p.add_argument("files", nargs="*", help="Öğrenilecek yevmiye/e-Defter dosyaları")
    learn_p.add_argument("--bank-prefix", default="102", help="Banka hesap öneki (varsayılan: 102)")
    learn_p.add_argument("--force", action="store_true")

    prof_p = sub.add_parser("profile-init", help="Yeni özelleştirilebilir profil TOML oluştur")
    prof_p.add_argument("name", help="Oluşturulacak profil adı")
    prof_p.add_argument(
        "--base",
        default="standard",
        choices=list_builtin_profiles(),
        help="Temel şablon profil",
    )
    prof_p.add_argument("-b", "--bank-account", default=None, help="Varsayılan banka hesap kodu")
    prof_p.add_argument("-o", "--output", help="Hedef dosya yolu")

    exp_p = sub.add_parser("export", help="Hafıza JSON dosyasını dışa aktar")
    exp_p.add_argument("output", help="Hedef JSON yolu")

    imp_p = sub.add_parser("import", help="Hafıza JSON dosyasını içe aktar ve birleştir")
    imp_p.add_argument("input", help="Kaynak JSON yolu")

    fgt_p = sub.add_parser(
        "forget",
        help="Hafızadan desenle eşleşen açıklama ve banka kayıtlarını sil (KVKK/GDPR)",
    )
    fgt_p.add_argument("pattern", help="Silinecek büyük/küçük harf duyarsız arama deseni")
    fgt_p.add_argument(
        "--dry-run",
        action="store_true",
        help="Diske yazmadan yalnızca silinecek kayıt sayısını göster",
    )

    ver_p = sub.add_parser(
        "verify",
        help="Luca MMP 14 sütunlu (A:N) fiş XLSX çıktılarını salt-okunur doğrula",
    )
    ver_p.add_argument(
        "files",
        nargs="*",
        help="Doğrulanacak Luca XLSX yolları (boşsa output/*_luca*.xlsx taranır)",
    )
    ver_p.add_argument(
        "--max-rows",
        type=int,
        default=MAX_ROWS_PER_SHEET,
        help="Sayfa başına maksimum veri satırı (varsayılan: 400)",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """bank2luca giriş noktası."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    handlers = {
        None: _cmd_auto,
        "run": _cmd_run,
        "learn": _cmd_learn,
        "profile-init": _cmd_profile_init,
        "export": _cmd_export,
        "import": _cmd_import,
        "forget": _cmd_forget,
        "verify": _cmd_verify,
    }
    handler = handlers[args.command]
    try:
        return handler(args)
    except KeyboardInterrupt:
        console.print("[yellow]İptal edildi.[/yellow]")
        return 130
    except ValueError as exc:
        console.print(f"[red]Hata:[/red] {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
