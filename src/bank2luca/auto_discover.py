"""Çalışma dizinindeki (PWD) dosyaları otomatik sınıflandırma ve profil algılama."""

from __future__ import annotations

import io
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path

from bank2luca.journal_learner import is_yevmiye_xml_member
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
OUTPUT_MARKERS = ("_luca", "luca_fis", "inceleme_raporu", "review_report", "bank2luca_")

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
    edefter_zips: tuple[Path, ...] = ()
    unknown: list[Path] = field(default_factory=list)

    @property
    def journal_files(self) -> list[Path]:
        """XML, XLSX yevmiye ve GİB e-Defter ZIP dosyalarını birlikte döndürür."""
        return [*self.journals_xml, *self.journals_xlsx, *self.edefter_zips]


def _should_skip_file(path: Path) -> bool:
    if path.name.startswith(".") or path.name.startswith("~$"):
        return True
    low_name = path.stem.lower()
    return any(marker in low_name for marker in OUTPUT_MARKERS)


def _should_skip_dir_part(part: str) -> bool:
    return part.startswith(".") or part in IGNORED_DIRS


def _header_blob(path: Path, max_rows: int = 25) -> str:
    try:
        rows = read_tabular_rows(path)
    except Exception:
        return ""
    return " ".join(
        normalize_header(cell) for row in rows[:max_rows] for cell in row if cell is not None
    )


def _classify_tabular_file(path: Path) -> str:
    header_blob = _header_blob(path)
    if not header_blob:
        return "unknown"

    has_date = any(tok in header_blob for tok in STATEMENT_DATE_TOKENS)
    has_desc = any(tok in header_blob for tok in STATEMENT_DESC_TOKENS)
    has_code = "hesap kodu" in header_blob
    has_entry_no = any(tok in header_blob for tok in ("fis no", "yevmiye no", "madde no"))
    has_debit_credit = "borc" in header_blob and "alacak" in header_blob
    has_amount = any(tok in header_blob for tok in STATEMENT_AMOUNT_TOKENS)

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
        head = path.read_bytes()[:8192]
    except OSError:
        return False
    return is_yevmiye_xml_member(path.name, head)


def _zip_contains_yevmiye(zf: zipfile.ZipFile, *, depth: int = 0) -> bool:
    for info in zf.infolist():
        if info.is_dir():
            continue
        lower_name = info.filename.lower()
        if lower_name.endswith(".xml") and _xml_zip_member_matches(zf, info):
            return True
        if depth == 0 and lower_name.endswith(".zip") and _nested_zip_matches(zf, info):
            return True
    return False


def _xml_zip_member_matches(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    try:
        with zf.open(info) as handle:
            head = handle.read(8192)
    except (zipfile.BadZipFile, RuntimeError, OSError, zlib.error, NotImplementedError):
        return False
    return is_yevmiye_xml_member(info.filename, head)


def _nested_zip_matches(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> bool:
    try:
        data = zf.read(info)
        with zipfile.ZipFile(io.BytesIO(data)) as nested:
            return _zip_contains_yevmiye(nested, depth=1)
    except (zipfile.BadZipFile, RuntimeError, OSError, zlib.error, NotImplementedError):
        return False


def _is_edefter_zip(path: Path) -> bool:
    try:
        with zipfile.ZipFile(path) as zf:
            return _zip_contains_yevmiye(zf, depth=0)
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
    result.edefter_zips = tuple(found_zips)
    return result


def _append_tabular_classification(result: DiscoveredFiles, path: Path) -> None:
    kind = _classify_tabular_file(path)
    if kind == "statement":
        result.statements.append(path)
    elif kind == "chart":
        result.charts.append(path)
    elif kind == "journal_xlsx":
        result.journals_xlsx.append(path)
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
        sample = path.read_bytes()[:4096].decode("utf-8-sig", errors="replace")
    except OSError:
        return "akbank_csv"
    delim = detect_csv_delimiter(sample, preferred=";")
    if delim == ",":
        return "akpos_csv"
    return "akbank_csv"


def _detect_xlsx_bank_profile(header_blob: str) -> str | None:
    signatures: tuple[tuple[str, tuple[str, ...]], ...] = (
        ("vakifbank_xlsx", ("hareket tarih", "b a", "islem no", "tckn")),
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
