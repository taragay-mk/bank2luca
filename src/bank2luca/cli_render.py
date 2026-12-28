"""bank2luca CLI Rich tablo, özet, keşif ve kalite alarmı çıktı yardımcıları."""

from __future__ import annotations

from pathlib import Path

from rich.console import Console
from rich.table import Table

from bank2luca.auto_discover import DiscoveredFiles
from bank2luca.models import UNMATCHED_FALLBACK_CODE, PipelineResult
from bank2luca.tabular import format_turkish_decimal

console = Console()


def _rel_display(path: Path, root: Path | None) -> str:
    if root is None:
        return path.name
    try:
        return str(path.relative_to(root))
    except ValueError:
        return path.name


def _format_duration(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    mins, secs = divmod(total, 60)
    return f"{mins} dk {secs:02d} sn"


def _format_layer_counts(counts: dict[str, int]) -> str:
    keys = ("CACHE", "RULE", "CHART", "LLM", "FALLBACK")
    return " | ".join(f"{key}:{counts.get(key, 0)}" for key in keys)


def _format_summary_amount(fx_total, tl_total, currency: str) -> str:
    if currency and currency != "TRY":
        return (
            f"{format_turkish_decimal(tl_total)} TL ({format_turkish_decimal(fx_total)} {currency})"
        )
    return f"{format_turkish_decimal(fx_total)} TL"


def _print_quality_alarm(fallback_rate: float) -> None:
    pct = fallback_rate * 100.0
    console.print(
        f"[bold red]KALİTE ALARMI: Eşleşmeyen ({UNMATCHED_FALLBACK_CODE}) oranı %{pct:.1f} "
        "(> %3 eşiği). Çıktıyı Luca'ya aktarmadan önce inceleme raporunu "
        "kontrol edin.[/bold red]"
    )


def _render_result(result: PipelineResult) -> None:
    if result.skipped_already_ingested:
        console.print(
            f"[yellow]Atlandı (daha önce işlenmiş):[/yellow] {result.statement_path.name}"
        )
        return

    prefix = "[yellow][DRY-RUN][/yellow] " if result.dry_run else ""
    table = Table(title=f"{prefix}bank2luca Sonuç — {result.statement_path.name}")
    table.add_column("Alan", style="cyan")
    table.add_column("Değer", style="white")
    table.add_row("Profil", result.profile_name)
    table.add_row("Banka Hesabı", result.bank_account_code)
    table.add_row("Hareket Sayısı", str(result.row_count))
    table.add_row("Eşleşen / Eşleşmeyen", f"{result.matched_count} / {result.unmatched_count}")
    if result.layer_counts:
        table.add_row("Katman Dağılımı", _format_layer_counts(result.layer_counts))
    table.add_row("İnceleme Gerekli", str(result.review_count))
    in_tl = result.total_in_tl if result.statement_currency != "TRY" else result.total_in
    out_tl = result.total_out_tl if result.statement_currency != "TRY" else result.total_out
    table.add_row(
        "Toplam Giriş (102 Borç)",
        _format_summary_amount(result.total_in, in_tl, result.statement_currency),
    )
    table.add_row(
        "Toplam Çıkış (102 Alacak)",
        _format_summary_amount(result.total_out, out_tl, result.statement_currency),
    )
    table.add_row("Luca Fiş Sayfası", str(result.voucher_count))
    table.add_row(
        "Fiş Dengesi", "[green]OK[/green]" if result.voucher_balance_ok else "[red]HATA[/red]"
    )
    table.add_row("Süre", _format_duration(result.elapsed_seconds))
    table.add_row(
        "Lokal Token",
        f"{result.llm_prompt_tokens} + {result.llm_completion_tokens} = {result.llm_total_tokens}",
    )
    if not result.dry_run:
        table.add_row("Luca Çıktı", str(result.luca_output_path))
        table.add_row("İnceleme Raporu", str(result.review_report_path))
    if result.llm_used:
        table.add_row("LLM Önerisi", str(result.llm_used))
    if result.skipped_virman_count:
        table.add_row("Atlanan Mükerrer Virman", str(result.skipped_virman_count))
    if result.skipped_booked_count:
        table.add_row("Defterde Mevcut (Atlanan)", str(result.skipped_booked_count))
    if result.skipped_reversal_count:
        table.add_row("Ters İşlem Çifti (Atlanan)", str(result.skipped_reversal_count))
    console.print(table)
    if result.quality_alarm:
        _print_quality_alarm(result.fallback_rate)
    for warning in result.warnings:
        console.print(f"[yellow]Uyarı:[/yellow] {warning}")


def _summary_row_style(result: PipelineResult) -> str:
    if not result.voucher_balance_ok or result.quality_alarm:
        return "bold red"
    needs_attention = (
        result.layer_counts.get("FALLBACK", 0) > 0
        or result.review_count > 0
        or result.llm_calls >= 10
        or result.elapsed_seconds >= 60.0
    )
    return "bold yellow" if needs_attention else ""


def _render_overall_summary(results: list[PipelineResult], *, dry_run: bool) -> None:
    active = [r for r in results if not r.skipped_already_ingested]
    if not active:
        return
    prefix = "[yellow][DRY-RUN][/yellow] " if dry_run else ""
    table = Table(title=f"{prefix}Genel Performans ve Dikkat Özeti")
    show_booked = any(r.skipped_booked_count > 0 for r in active)
    columns = [
        "Banka Hesabı",
        "Dosya",
        "Hareket",
        *(["Defterde"] if show_booked else []),
        "Det.%",
        "LLM",
        "Lokal Token",
        "Süre",
        "İnceleme",
        "Denge",
    ]
    for col in columns:
        table.add_column(col)

    total_rows = total_booked = total_rev = total_det = total_llm = total_tokens = 0
    total_fallback = total_review = 0
    total_elapsed = 0.0
    all_balanced = True
    for r in active:
        active_rows = max(0, r.row_count - r.skipped_booked_count - r.skipped_reversal_count)
        det_count = max(0, active_rows - r.llm_used - r.unmatched_count)
        det_pct = (det_count / active_rows * 100.0) if active_rows else 100.0
        if not r.voucher_balance_ok:
            all_balanced = False
        row_cells = [
            r.bank_account_code,
            r.statement_path.name,
            str(r.row_count),
            *([str(r.skipped_booked_count)] if show_booked else []),
            f"{det_pct:.1f}%",
            str(r.llm_calls),
            str(r.llm_total_tokens),
            _format_duration(r.elapsed_seconds),
            str(r.review_count),
            "OK" if r.voucher_balance_ok else "HATA",
        ]
        table.add_row(*row_cells, style=_summary_row_style(r))
        total_rows += r.row_count
        total_booked += r.skipped_booked_count
        total_rev += r.skipped_reversal_count
        total_det += max(0, det_count)
        total_llm += r.llm_calls
        total_tokens += r.llm_total_tokens
        total_fallback += r.layer_counts.get("FALLBACK", 0)
        total_review += r.review_count
        total_elapsed += r.elapsed_seconds

    total_active = max(0, total_rows - total_booked - total_rev)
    overall_det = (total_det / total_active * 100.0) if total_active else 100.0
    total_cells = [
        "TOPLAM",
        f"{len(active)} dosya",
        str(total_rows),
        *([str(total_booked)] if show_booked else []),
        f"{overall_det:.1f}%",
        str(total_llm),
        str(total_tokens),
        _format_duration(total_elapsed),
        str(total_review),
        "OK" if all_balanced else "HATA",
    ]
    table.add_row(*total_cells, style="bold cyan")
    console.print(table)
    if total_active > 0 and total_fallback >= 2 and (total_fallback / total_active) > 0.03:
        _print_quality_alarm(total_fallback / total_active)


def _print_discovered(
    discovered: DiscoveredFiles,
    *,
    dry_run: bool = False,
    company_name: str = "",
) -> None:
    rows: list[tuple[str, Path]] = [
        *[("Hesap Planı", p) for p in discovered.charts],
        *[("e-Defter XML", p) for p in discovered.journals_xml],
        *[("Yevmiye XLSX", p) for p in discovered.journals_xlsx],
        *[("Muavin XLSX", p) for p in discovered.muavins],
        *[("GİB e-Defter ZIP", p) for p in discovered.edefter_zips],
        *[("Banka Ekstresi", p) for p in discovered.statements],
    ]
    if not rows:
        return
    prefix = "[yellow][DRY-RUN][/yellow] " if dry_run else ""
    suffix = f" — {company_name}" if company_name else ""
    table = Table(title=f"{prefix}Keşfedilen Dosyalar{suffix}")
    table.add_column("Tür", style="cyan")
    table.add_column("Yol", style="white")
    for label, path in rows:
        table.add_row(label, _rel_display(path, discovered.root))
    console.print(table)
    for note in discovered.notes:
        console.print(f"[cyan]Not:[/cyan] {note}")


def _render_new_102_mappings(newly_learned: list[tuple[str, str, str]]) -> None:
    if not newly_learned:
        return
    console.print(
        "[cyan]Bu çalıştırmada yeni eşleştirilen 102 hesapları "
        "(yanlış olan varsa --bank-account veya önbellekten düzeltebilirsiniz):[/cyan]"
    )
    for fname, code, name in newly_learned:
        label = f"{code} - {name}" if name else code
        console.print(f"  {fname} -> {label}")


def _render_verification_report(report) -> None:
    status = "[green]GEÇTİ[/green]" if report.ok else "[red]HATALI[/red]"
    table = Table(title=f"Luca Doğrulama — {report.path.name} ({status})")
    table.add_column("Metrik", style="cyan")
    table.add_column("Değer", style="white")
    table.add_row("Sayfa Sayısı", str(report.sheet_count))
    table.add_row("Satır Sayısı", str(report.row_count))
    table.add_row("Fiş Sayısı", str(report.voucher_count))
    table.add_row("Toplam Borç", f"{format_turkish_decimal(report.total_debit)} TL")
    table.add_row("Toplam Alacak", f"{format_turkish_decimal(report.total_credit)} TL")
    table.add_row("Hata / Uyarı", f"{len(report.errors)} / {len(report.warnings)}")
    console.print(table)
    for err in report.errors:
        console.print(f"[red]Hata:[/red] {err}")
    for warn in report.warnings[:20]:
        console.print(f"[yellow]Uyarı:[/yellow] {warn}")
    if len(report.warnings) > 20:
        console.print(f"[yellow]Uyarı:[/yellow] ... ve {len(report.warnings) - 20} uyarı daha.")
