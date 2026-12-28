"""Çalışma dizinindeki (PWD) dosyaları otomatik sınıflandırma ve profil algılama."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from bank2luca.journal_learner import is_yevmiye_xml_member, parse_luca_voucher_banner
from bank2luca.pdf_reader import SCANNED_PDF_WARNING, is_text_based_pdf
from bank2luca.safe_xml import iter_zip_xml_members
from bank2luca.tabular import detect_csv_delimiter, normalize_header, read_tabular_rows

IGNORED_DIRS = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".bank2luca",
        "output",
        "data",
        "rules",
        "profiles",
        "node_modules",
    }
)
SUPPORTED_EXTENSIONS = frozenset({".csv", ".xlsx", ".xlsm", ".xml", ".zip"})
OUTPUT_MARKERS = (
    "_luca",
    "_inceleme",
    "luca_fis",
    "inceleme_raporu",
    "review_report",
    "bank2luca_",
)

STATEMENT_DATE_TOKENS = ("tarih", "date", "valor", "hareket tarih", "islem tarihi")
STATEMENT_DESC_TOKENS = ("aciklama", "ac klama", "detay", "description", "fis aciklama", "etiket")
STATEMENT_AMOUNT_TOKENS = (
    "tutar",
    "islem tutari",
    "miktar",
    "amount",
    "giren",
    "cikan",
    "hareket tutari",
)


@dataclass
class DiscoveredFiles:
    """Otomatik keşif ile sınıflandırılmış dosya grupları."""

    root: Path | None = None
    statements: list[Path] = field(default_factory=list)
    charts: list[Path] = field(default_factory=list)
    journals_xml: list[Path] = field(default_factory=list)
    journals_xlsx: list[Path] = field(default_factory=list)
    muavins: list[Path] = field(default_factory=list)
    edefter_zips: tuple[Path, ...] = ()
    unknown: list[Path] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def journal_files(self) -> list[Path]:
        """XML, XLSX yevmiye ve GİB e-Defter ZIP dosyalarını birlikte döndürür."""
        return [*self.journals_xml, *self.journals_xlsx, *self.edefter_zips]


def _should_skip_file(path: Path) -> bool:
    if path.name.startswith(".") or path.name.startswith("~$"):
        return True
    if path.name.lower().startswith("converted_to_xlsx_"):
        return True
    low_name = path.stem.lower()
    return any(marker in low_name for marker in OUTPUT_MARKERS)


def _windows_libreoffice_candidates() -> list[Path]:
    roots: list[Path] = []
    for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            roots.append(Path(raw))
    if not roots:
        roots.extend([Path(r"C:\Program Files"), Path(r"C:\Program Files (x86)")])
    candidates: list[Path] = []
    for root in roots:
        candidates.append(root / "LibreOffice" / "program" / "soffice.com")
        candidates.append(root / "LibreOffice" / "program" / "soffice.exe")
    return candidates


def find_libreoffice_binary() -> str | None:
    """Linux, Windows 11 ve macOS üzerinde headless LibreOffice çalıştırıcısını bulur."""
    if sys.platform == "win32":
        for name in ("soffice.com", "soffice", "libreoffice"):
            found = shutil.which(name)
            if found:
                return found
        for candidate in _windows_libreoffice_candidates():
            if candidate.is_file():
                return str(candidate)
        return None

    for name in ("libreoffice", "soffice"):
        found = shutil.which(name)
        if found:
            return found

    if sys.platform == "darwin":
        mac_app = Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")
        if mac_app.is_file():
            return str(mac_app)
    return None


def convert_xls_files(
    root: Path,
    *,
    max_depth: int = 3,
    dry_run: bool = False,
) -> tuple[list[Path], list[str]]:
    """LibreOffice varsa `.xls` dosyalarını Linux/Windows/macOS'ta `.xlsx`'e çevirip arşivler."""
    converted: list[Path] = []
    notes: list[str] = []
    resolved = root.resolve()
    if not resolved.is_dir():
        return converted, notes

    xls_files = _find_xls_files(resolved, max_depth=max_depth)
    if not xls_files:
        return converted, notes

    soffice = find_libreoffice_binary()
    if not soffice:
        notes.append(
            "LibreOffice bulunamadı: .xls dosyasını .xlsx olarak kaydedin veya LibreOffice kurun"
        )
        return converted, notes

    for xls_path in xls_files:
        if dry_run:
            notes.append(
                "[DRY-RUN] .xls bulundu — normal çalıştırmada LibreOffice ile .xlsx'e "
                f"dönüştürülecek ({xls_path.name})"
            )
            continue
        out_path = _run_libreoffice_convert(soffice, xls_path)
        if out_path is not None:
            converted.append(out_path)
            notes.append(f".xls dönüştürüldü: {xls_path.name} -> {out_path.name}")
    return converted, notes


def _find_xls_files(root: Path, *, max_depth: int) -> list[Path]:
    found: list[Path] = []
    iterator = root.iterdir() if max_depth <= 0 else root.rglob("*")
    for entry in iterator:
        if not entry.is_file() or entry.suffix.lower() != ".xls":
            continue
        if _should_skip_file(entry):
            continue
        if max_depth > 0:
            parent_parts = entry.relative_to(root).parts[:-1]
            if len(parent_parts) > max_depth or any(_should_skip_dir_part(p) for p in parent_parts):
                continue
        found.append(entry)
    return sorted(found)


def _unique_archive_path(xls_path: Path) -> Path:
    archived = xls_path.with_name(f"Converted_to_xlsx_{xls_path.name}")
    if not archived.exists():
        return archived
    counter = 2
    while True:
        candidate = xls_path.with_name(
            f"Converted_to_xlsx_{xls_path.stem}_{counter}{xls_path.suffix}"
        )
        if not candidate.exists():
            return candidate
        counter += 1


def _run_libreoffice_convert(soffice: str, xls_path: Path) -> Path | None:
    resolved_input = xls_path.resolve()
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_dir_path = Path(tmp_dir)
        input_path = tmp_dir_path / f"input{resolved_input.suffix}"
        try:
            shutil.copy2(resolved_input, input_path)
            proc = subprocess.run(
                [
                    soffice,
                    "--headless",
                    "--convert-to",
                    "xlsx",
                    "--outdir",
                    str(tmp_dir_path),
                    str(input_path),
                ],
                check=False,
                timeout=60,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (subprocess.TimeoutExpired, OSError):
            return None
        if proc.returncode != 0:
            return None
        tmp_out = tmp_dir_path / f"{input_path.stem}.xlsx"
        if not tmp_out.is_file():
            return None
        out_xlsx = xls_path.with_suffix(".xlsx")
        shutil.move(str(tmp_out), str(out_xlsx))
    xls_path.rename(_unique_archive_path(xls_path))
    return out_xlsx


def _should_skip_dir_part(part: str) -> bool:
    return part.startswith(".") or part in IGNORED_DIRS


def _inspect_tabular_rows(path: Path, max_rows: int = 30) -> tuple[str, str, bool]:
    try:
        rows = read_tabular_rows(path)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile, RuntimeError):
        return "", "", False
    head_rows = rows[:max_rows]
    banner_blob = " ".join(
        normalize_header(cell) for row in head_rows[:10] for cell in row if cell is not None
    )
    has_voucher_banner = any(parse_luca_voucher_banner(row) is not None for row in rows[:60])
    header_blob = " ".join(
        normalize_header(cell) for row in head_rows for cell in row if cell is not None
    )
    return header_blob, banner_blob, has_voucher_banner


def _header_blob(path: Path, max_rows: int = 30) -> str:
    header_blob, _, _ = _inspect_tabular_rows(path, max_rows=max_rows)
    return header_blob


def _classify_tabular_file(path: Path) -> str:
    header_blob, banner_blob, has_voucher_banner = _inspect_tabular_rows(path, max_rows=30)
    if not header_blob:
        return "unknown"

    stem_low = path.stem.lower()
    has_date = any(tok in header_blob for tok in STATEMENT_DATE_TOKENS)
    has_desc = any(tok in header_blob for tok in STATEMENT_DESC_TOKENS)
    has_code = "hesap kodu" in header_blob
    has_name = "hesap adi" in header_blob
    has_entry_no = any(tok in header_blob for tok in ("fis no", "yevmiye no", "madde no"))
    has_debit_credit = "borc" in header_blob and "alacak" in header_blob
    has_amount = any(tok in header_blob for tok in STATEMENT_AMOUNT_TOKENS)

    if has_code and (
        has_entry_no
        or has_voucher_banner
        or "yevmiye defteri" in banner_blob
        or ("yevmiye" in stem_low and has_debit_credit)
    ):
        return "journal_xlsx"
    if ("muavin" in stem_low or "muavin" in banner_blob) and (
        has_debit_credit or has_code or has_date
    ):
        return "muavin_xlsx"
    if has_code and (has_name or "mizan" in banner_blob or "mizan" in stem_low):
        return "chart"
    if "hesap plani" in stem_low or "hesap_plani" in stem_low:
        return "chart"
    if has_date and (has_debit_credit or has_amount or has_desc):
        return "statement"
    if has_code:
        return "chart"
    return "unknown"


def _is_edefter_xml(path: Path) -> bool:
    try:
        head = path.read_bytes()[:8192]
    except OSError:
        return False
    return is_yevmiye_xml_member(path.name, head)


def _is_edefter_zip(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return any(
                is_yevmiye_xml_member(name, head)
                for name, head in iter_zip_xml_members(zf, max_depth=1, head_bytes=8192)
            )
    except (zipfile.BadZipFile, RuntimeError, OSError, zlib.error, NotImplementedError):
        return False


def _iter_candidate_files(root: Path, *, max_depth: int) -> list[Path]:
    files: list[Path] = []
    if max_depth <= 0:
        for entry in root.iterdir():
            if entry.is_file() and _is_candidate_file(entry):
                files.append(entry)
        return files

    for entry in root.rglob("*"):
        if not entry.is_file():
            continue
        rel_parts = entry.relative_to(root).parts
        parent_parts = rel_parts[:-1]
        if len(parent_parts) > max_depth:
            continue
        if any(_should_skip_dir_part(part) for part in parent_parts):
            continue
        if _is_candidate_file(entry):
            files.append(entry)
    return files


def _is_candidate_file(path: Path) -> bool:
    return path.suffix.lower() in SUPPORTED_EXTENSIONS and not _should_skip_file(path)


def discover_directory(root: Path, *, max_depth: int = 3) -> DiscoveredFiles:
    """Belirtilen dizin ve alt klasörlerini `max_depth` derinliğe kadar tarayıp sınıflandırır."""
    resolved = root.resolve()
    result = DiscoveredFiles(root=resolved)
    if not resolved.is_dir():
        return result

    found_zips: list[Path] = []
    for path in sorted(_iter_candidate_files(resolved, max_depth=max_depth)):
        suffix = path.suffix.lower()
        if suffix == ".xml":
            target = result.journals_xml if _is_edefter_xml(path) else result.unknown
            target.append(path)
        elif suffix == ".zip":
            if _is_edefter_zip(path):
                found_zips.append(path)
        else:
            _append_tabular_classification(result, path)
    _discover_digital_pdfs(resolved, max_depth=max_depth, result=result)
    result.edefter_zips = tuple(found_zips)
    return result


def _is_valid_pdf_entry(entry: Path, root: Path, *, max_depth: int) -> bool:
    if not entry.is_file() or entry.suffix.lower() != ".pdf" or _should_skip_file(entry):
        return False
    if max_depth <= 0:
        return True
    parent_parts = entry.relative_to(root).parts[:-1]
    return len(parent_parts) <= max_depth and not any(
        _should_skip_dir_part(p) for p in parent_parts
    )


def _add_note_once(notes: list[str], note: str) -> None:
    if note not in notes:
        notes.append(note)


def _discover_digital_pdfs(root: Path, *, max_depth: int, result: DiscoveredFiles) -> None:
    akbank_note = "Akbank PDF atlandı — komisyon (KS:) kırılımı için CSV kullanın"
    existing_tabular_by_dir: dict[Path, list[Path]] = {}
    for stmt in result.statements:
        existing_tabular_by_dir.setdefault(stmt.parent, []).append(stmt)

    entries = root.iterdir() if max_depth <= 0 else root.rglob("*")
    for entry in sorted(entries):
        if not _is_valid_pdf_entry(entry, root, max_depth=max_depth):
            continue
        if "akbank" in entry.stem.lower():
            _add_note_once(result.notes, akbank_note)
            continue
        siblings = existing_tabular_by_dir.get(entry.parent, [])
        if any(_pdf_covered_by_tabular(entry, sib) for sib in siblings):
            result.notes.append(f"PDF atlandı (XLSX/CSV öncelikli): {entry.name}")
            continue
        if not is_text_based_pdf(entry):
            _add_note_once(result.notes, SCANNED_PDF_WARNING)
            continue
        result.statements.append(entry)


def _pdf_covered_by_tabular(pdf_path: Path, tabular_path: Path) -> bool:
    pdf_stem = normalize_header(pdf_path.stem)
    tab_stem = normalize_header(tabular_path.stem)
    return bool(pdf_stem and pdf_stem == tab_stem)


def _append_tabular_classification(result: DiscoveredFiles, path: Path) -> None:
    kind = _classify_tabular_file(path)
    if kind == "statement":
        result.statements.append(path)
    elif kind == "chart":
        result.charts.append(path)
    elif kind == "journal_xlsx":
        result.journals_xlsx.append(path)
    elif kind == "muavin_xlsx":
        result.muavins.append(path)
    else:
        result.unknown.append(path)


def discover_workspace_files(root: Path, recursive: bool = False) -> DiscoveredFiles:
    """`discover_directory` sarmalayıcısı (geriye dönük uyumluluk için)."""
    return discover_directory(root, max_depth=3 if recursive else 0)


def _detect_csv_bank_profile(path: Path, header_blob: str) -> str | None:
    if "tarih" not in header_blob or "tutar" not in header_blob or "bakiye" not in header_blob:
        return None
    if "ac klama" in header_blob:
        return "akpos_csv"
    try:
        with path.open("rb") as handle:
            sample = handle.read(4096).decode("utf-8-sig", errors="replace")
    except OSError:
        return "akbank_csv"
    delim = detect_csv_delimiter(sample, preferred=";")
    if delim == ",":
        return "akpos_csv"
    return "akbank_csv"


def _detect_xlsx_bank_profile(header_blob: str) -> str | None:
    signatures: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("vakifbank_xlsx", ("hareket tarih", "b a", "islem no", "tutar")),
        ("qnb_xlsx", ("islem tarihi", "valor tarihi", "fis aciklama", "b a")),
        ("isbank_xlsx", ("tarih saat", "ek hesap bakiyesi", "islem tutari")),
        ("garanti_xlsx", ("etiket", "dekont no", "tutar", "bakiye")),
    )
    for profile_name, markers in signatures:
        if all(marker in header_blob for marker in markers):
            return profile_name
    return None


def detect_statement_profile(path: Path) -> str:
    """Ekstre başlık imzalarına göre banka profilini veya genel profili algılar."""
    if path.suffix.lower() == ".pdf":
        return "pdf_digital"
    header_blob = _header_blob(path)
    if not header_blob:
        return "standard"

    suffix = path.suffix.lower()
    if suffix == ".csv":
        csv_profile = _detect_csv_bank_profile(path, header_blob)
        if csv_profile is not None:
            return csv_profile
    elif suffix in (".xlsx", ".xlsm"):
        xlsx_profile = _detect_xlsx_bank_profile(header_blob)
        if xlsx_profile is not None:
            return xlsx_profile

    has_split = (
        ("borc" in header_blob and "alacak" in header_blob)
        or ("giren" in header_blob and "cikan" in header_blob)
        or ("debit" in header_blob and "credit" in header_blob)
    )
    if has_split:
        return "standard"
    if any(tok in header_blob for tok in STATEMENT_AMOUNT_TOKENS):
        return "signed_amount"
    return "standard"
