"""bank2luca komut satırı arayüzü (parametresiz PWD akışı + alt komutlar)."""

from __future__ import annotations

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from rich.console import Console
from rich.table import Table

from bank2luca import __version__
from bank2luca.assets import list_builtin_profiles
from bank2luca.auto_discover import (
    DiscoveredFiles,
    detect_statement_profile,
    discover_directory,
)
from bank2luca.journal_learner import learn_from_journal_file
from bank2luca.llm_client import (
    DEFAULT_OLLAMA_BASE_URL,
    OllamaClient,
    OllamaConfig,
    ensure_ollama_ready,
)
from bank2luca.memory import MemoryStore
from bank2luca.models import PipelineResult
from bank2luca.pipeline import load_or_refresh_chart, run_statement_pipeline
from bank2luca.tabular import format_turkish_decimal
from bank2luca.workspace import WorkspacePaths, init_profile_file, load_profile

console = Console()


def _prompt_bank_account_code(default_code: str = "") -> str:
    """Boş girişe izin vermeden kullanıcıdan banka hesap kodu alır."""
    cleaned_default = default_code.strip()
    if cleaned_default:
        return cleaned_default
    if not sys.stdin.isatty():
        raise ValueError(
            "bank_account_code boş olamaz. --bank-account parametresiyle veya profil içinde verin."
        )
    while True:
        entered = console.input(
            "[bold cyan]Banka hesap kodu (ör. 102.01.001): [/bold cyan]"
        ).strip()
        if entered:
            return entered
        console.print("[red]Banka hesap kodu boş bırakılamaz.[/red]")


def _require_bank_account_code(code: str | None) -> str:
    """Komut satırı parametresinden gelen banka hesap kodunun boş olmamasını doğrular."""
    if code is None:
        return ""
    cleaned = code.strip()
    if not cleaned:
        raise ValueError("bank_account_code boş olamaz.")
    return cleaned


def _prepare_llm(args: argparse.Namespace, llm_config: OllamaConfig) -> bool:
    if getattr(args, "no_llm", False):
        return False
    auto_start = not getattr(args, "no_auto_start_ollama", False)
    status = ensure_ollama_ready(llm_config, auto_start=auto_start)
    if status.started_process:
        console.print(f"[cyan]Ollama arka planda başlatıldı (model: {status.model or '-'})[/cyan]")
    if status.warning:
        console.print(f"[yellow]Uyarı:[/yellow] {status.warning}")
    return status.available


def _build_ollama_config(args: argparse.Namespace) -> OllamaConfig:
    return OllamaConfig(
        base_url=getattr(args, "ollama_url", DEFAULT_OLLAMA_BASE_URL),
        model=getattr(args, "model", None) or None,
    )


def _render_result(result: PipelineResult) -> None:
    if result.skipped_already_ingested:
        console.print(
            f"[yellow]Atlandı (daha önce işlenmiş):[/yellow] {result.statement_path.name}"
        )
        return

    table = Table(title=f"bank2luca Sonuç — {result.statement_path.name}")
    table.add_column("Alan", style="cyan")
    table.add_column("Değer", style="white")
    table.add_row("Profil", result.profile_name)
    table.add_row("Banka Hesabı", result.bank_account_code)
    table.add_row("Hareket Sayısı", str(result.row_count))
    table.add_row("Eşleşen / Eşleşmeyen", f"{result.matched_count} / {result.unmatched_count}")
    table.add_row("İnceleme Gerekli", str(result.review_count))
    table.add_row("Toplam Giriş", format_turkish_decimal(result.total_in))
    table.add_row("Toplam Çıkış", format_turkish_decimal(result.total_out))
    table.add_row("Luca Fiş Sayfası", str(result.voucher_count))
    table.add_row("Luca Çıktı", str(result.luca_output_path))
    table.add_row("İnceleme Raporu", str(result.review_report_path))
    if result.llm_used:
        table.add_row("LLM Önerisi", str(result.llm_used))
    console.print(table)
    for warning in result.warnings:
        console.print(f"[yellow]Uyarı:[/yellow] {warning}")


def _run_single_auto_statement(
    statement_path: Path,
    workspace: WorkspacePaths,
    chart_path: Path | None,
    configured_bank_code: str,
    llm_client: OllamaClient | None,
    profile_override: str | None = None,
    force: bool = False,
) -> PipelineResult:
    """PWD otomatik akışında tek bir banka ekstresini algılayıp işler."""
    profile_name = profile_override or detect_statement_profile(statement_path)
    profile = load_profile(profile_name, workspace=workspace)
    bank_code = configured_bank_code or profile.bank_account_code
    bank_code = _prompt_bank_account_code(bank_code)
    return run_statement_pipeline(
        statement_path=statement_path,
        profile=profile,
        workspace=workspace,
        bank_account_code=bank_code,
        chart_path=chart_path,
        llm_client=llm_client,
        force=force,
    )


def _rel_display(path: Path, root: Path | None) -> str:
    if root is None:
        return path.name
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def _print_discovered(discovered: DiscoveredFiles) -> None:
    rows: list[tuple[str, Path]] = [
        *[("Hesap Planı", p) for p in discovered.charts],
        *[("e-Defter XML", p) for p in discovered.journals_xml],
        *[("Yevmiye XLSX", p) for p in discovered.journals_xlsx],
        *[("GİB e-Defter ZIP", p) for p in discovered.edefter_zips],
        *[("Banka Ekstresi", p) for p in discovered.statements],
    ]
    if not rows:
        return
    table = Table(title="Keşfedilen Dosyalar")
    table.add_column("Tür", style="cyan")
    table.add_column("Yol", style="white")
    for label, path in rows:
        table.add_row(label, _rel_display(path, discovered.root))
    console.print(table)


def _cmd_auto(args: argparse.Namespace) -> int:
    workspace = WorkspacePaths.from_root(Path.cwd())
    workspace.ensure_dirs()
    discovered = discover_directory(workspace.root, max_depth=3)
    _print_discovered(discovered)
    chart_path = discovered.charts[0] if discovered.charts else None
    if chart_path is not None:
        chart, _ = load_or_refresh_chart(workspace, chart_path=chart_path)
        console.print(
            f"[green]Hesap planı önbelleğe alındı:[/green] "
            f"{_rel_display(chart_path, discovered.root)} ({len(chart)})"
        )

    journal_files = discovered.journal_files
    if journal_files:
        memory = MemoryStore.load(workspace.memory_path)
        for journal in journal_files:
            info = learn_from_journal_file(journal, memory, force=False)
            if not info["skipped"]:
                console.print(
                    f"[green]Öğrenildi:[/green] {_rel_display(journal, discovered.root)} "
                    f"({info['learned']} kayıt)"
                )
        memory.save()

    if not discovered.statements:
        console.print("[yellow]Çalışma dizininde işlenecek banka ekstresi bulunamadı.[/yellow]")
        return 0

    configured_code = _require_bank_account_code(getattr(args, "bank_account", None))
    profile_override = (getattr(args, "profile", None) or "").strip() or None
    llm_config = _build_ollama_config(args)
    llm_client = (
        OllamaClient(
            base_url=llm_config.base_url,
            model=llm_config.model,
            timeout=llm_config.timeout,
        )
        if _prepare_llm(args, llm_config)
        else None
    )
    for statement in discovered.statements:
        result = _run_single_auto_statement(
            statement_path=statement,
            workspace=workspace,
            chart_path=chart_path,
            configured_bank_code=configured_code,
            llm_client=llm_client,
            profile_override=profile_override,
            force=getattr(args, "force", False),
        )
        _render_result(result)
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    statement_path = Path(args.statement)
    if not statement_path.is_file():
        console.print(f"[red]Ekstre dosyası bulunamadı:[/red] {statement_path}")
        return 1

    workspace = WorkspacePaths.from_root(Path.cwd())
    profile_ref = args.profile or detect_statement_profile(statement_path)
    profile = load_profile(profile_ref, workspace=workspace)
    supplied_code = _require_bank_account_code(args.bank_account)
    bank_code = _prompt_bank_account_code(supplied_code or profile.bank_account_code)
    chart_path = Path(args.chart) if args.chart else None
    out_dir = Path(args.output) if args.output else None
    llm_config = _build_ollama_config(args)
    llm_client = (
        OllamaClient(
            base_url=llm_config.base_url,
            model=llm_config.model,
            timeout=llm_config.timeout,
        )
        if _prepare_llm(args, llm_config)
        else None
    )

    result = run_statement_pipeline(
        statement_path=statement_path,
        profile=profile,
        workspace=workspace,
        bank_account_code=bank_code,
        chart_path=chart_path,
        output_dir=out_dir,
        llm_client=llm_client,
        force=args.force,
    )
    _render_result(result)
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


def build_parser() -> argparse.ArgumentParser:
    """CLI argüman ayrıştırıcısını oluşturur."""
    parser = argparse.ArgumentParser(
        prog="bank2luca",
        description="Banka ekstrelerini Luca MMP 14 sütunlu MF fişlerine dönüştürür.",
    )
    parser.add_argument("--version", action="version", version=f"bank2luca {__version__}")
    parser.add_argument(
        "-p",
        "--profile",
        help="Profil adı veya TOML yolu (boşsa her ekstre için otomatik algılanır)",
    )
    parser.add_argument("--bank-account", help="Varsayılan banka hesap kodu (ör. 102.01.001)")
    parser.add_argument("--llm", action="store_true", help="Eşleşmeyen satırlar için Ollama kullan")
    parser.add_argument("--no-llm", action="store_true", help="Ollama desteğini devre dışı bırak")
    parser.add_argument(
        "--no-auto-start-ollama",
        action="store_true",
        help="Ollama kapalıysa arka planda otomatik başlatma",
    )
    parser.add_argument(
        "--ollama-url",
        default=DEFAULT_OLLAMA_BASE_URL,
        help="Ollama sunucu adresi",
    )
    parser.add_argument("--model", help="Ollama model adı (boşsa /api/tags ile seçilir)")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Daha önce işlenen dosyayı yeniden işle",
    )

    sub = parser.add_subparsers(dest="command")

    run_p = sub.add_parser("run", help="Belirtilen banka ekstresini işle")
    run_p.add_argument("statement", help="Banka ekstresi CSV veya XLSX yolu")
    run_p.add_argument("-p", "--profile", help="Profil adı veya TOML yolu")
    run_p.add_argument("-b", "--bank-account", help="Banka hesap kodu (ör. 102.01.001)")
    run_p.add_argument("-c", "--chart", help="Hesap planı XLSX/CSV yolu")
    run_p.add_argument("-o", "--output", help="Çıktı klasörü")
    run_p.add_argument("--llm", action="store_true", help="Eşleşmeyen satırlar için Ollama kullan")
    run_p.add_argument("--no-llm", action="store_true", help="Ollama desteğini devre dışı bırak")
    run_p.add_argument(
        "--no-auto-start-ollama",
        action="store_true",
        help="Ollama kapalıysa arka planda otomatik başlatma",
    )
    run_p.add_argument("--ollama-url", default=DEFAULT_OLLAMA_BASE_URL)
    run_p.add_argument("--model")
    run_p.add_argument("--force", action="store_true")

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
    }
    handler = handlers[args.command]
    try:
        return handler(args)
    except ValueError as exc:
        console.print(f"[red]Hata:[/red] {exc}")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
