"""Çalışma dizinindeki (PWD) dosyaları otomatik sınıflandırma ve profil algılama."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from bank2luca.tabular import normalize_header, read_tabular_rows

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
SUPPORTED_EXTENSIONS = frozenset({".csv", ".xlsx", ".xlsm", ".xml"})
OUTPUT_MARKERS = ("luca_fis", "inceleme_raporu", "review_report", "bank2luca_")


@dataclass
class DiscoveredFiles:
    """Otomatik keşif ile sınıflandırılmış dosya grupları."""

    statements: list[Path] = field(default_factory=list)
    charts: list[Path] = field(default_factory=list)
    journals_xml: list[Path] = field(default_factory=list)
    journals_xlsx: list[Path] = field(default_factory=list)
    unknown: list[Path] = field(default_factory=list)


def _should_skip_file(path: Path) -> bool:
    if path.name.startswith(".") or path.name.startswith("~$"):
        return True
    low_name = path.stem.lower()
    return any(marker in low_name for marker in OUTPUT_MARKERS)


def _classify_tabular_file(path: Path) -> str:
    try:
        rows = read_tabular_rows(path)
    except Exception:
        return "unknown"
    header_blob = " ".join(
        normalize_header(cell) for row in rows[:20] for cell in row if cell is not None
    )
    if not header_blob:
        return "unknown"

    has_date = any(tok in header_blob for tok in ("tarih", "date", "valor"))
    has_desc = any(tok in header_blob for tok in ("aciklama", "detay", "description"))
    has_code = "hesap kodu" in header_blob
    has_entry_no = any(tok in header_blob for tok in ("fis no", "yevmiye no", "madde no"))
    has_debit_credit = "borc" in header_blob and "alacak" in header_blob
    has_amount = any(tok in header_blob for tok in ("tutar", "miktar", "amount", "giren", "cikan"))

    if has_code and (has_entry_no or ("yevmiye" in path.stem.lower() and has_debit_credit)):
        return "journal_xlsx"
    if has_code and not has_date:
        return "chart"
    if "hesap plani" in path.stem.lower() or "hesap_plani" in path.stem.lower():
        return "chart"
    if has_date and (has_debit_credit or has_amount or has_desc):
        return "statement"
    if has_code:
        return "chart"
    return "unknown"


def _is_edefter_xml(path: Path) -> bool:
    try:
        head = path.read_text(encoding="utf-8", errors="ignore")[:8192]
    except OSError:
        return False
    markers = ("entryHeader", "entryDetail", "gl-cor", "xbrli", "accountingEntries")
    return any(marker in head for marker in markers)


def discover_workspace_files(root: Path, recursive: bool = False) -> DiscoveredFiles:
    """Dizindeki ekstre, hesap planı ve yevmiye dosyalarını otomatik sınıflandırır."""
    result = DiscoveredFiles()
    if not root.is_dir():
        return result

    candidates = _iter_candidate_files(root, recursive=recursive)
    for path in sorted(candidates):
        suffix = path.suffix.lower()
        if suffix == ".xml":
            if _is_edefter_xml(path):
                result.journals_xml.append(path)
            else:
                result.unknown.append(path)
            continue
        kind = _classify_tabular_file(path)
        if kind == "statement":
            result.statements.append(path)
        elif kind == "chart":
            result.charts.append(path)
        elif kind == "journal_xlsx":
            result.journals_xlsx.append(path)
        else:
            result.unknown.append(path)
    return result


def _iter_candidate_files(root: Path, recursive: bool) -> list[Path]:
    files: list[Path] = []
    iterator = root.rglob("*") if recursive else root.iterdir()
    for entry in iterator:
        if not entry.is_file():
            continue
        if recursive:
            rel_parts = set(entry.relative_to(root).parts[:-1])
            if rel_parts & IGNORED_DIRS:
                continue
        if entry.suffix.lower() not in SUPPORTED_EXTENSIONS:
            continue
        if _should_skip_file(entry):
            continue
        files.append(entry)
    return files


def detect_statement_profile(path: Path) -> str:
    """Ekstre başlıklarına göre `standard` veya `signed_amount` profilini tahmin eder."""
    try:
        rows = read_tabular_rows(path)
    except Exception:
        return "standard"
    header_blob = " ".join(
        normalize_header(cell) for row in rows[:20] for cell in row if cell is not None
    )
    has_split = (
        ("borc" in header_blob and "alacak" in header_blob)
        or ("giren" in header_blob and "cikan" in header_blob)
        or ("debit" in header_blob and "credit" in header_blob)
    )
    if has_split:
        return "standard"
    if any(tok in header_blob for tok in ("tutar", "islem tutari", "amount", "hareket tutari")):
        return "signed_amount"
    return "standard"
