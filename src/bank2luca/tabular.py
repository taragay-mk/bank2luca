"""Ortak tablo okuma/yazma, tarih, Türkçe Decimal ve güvenli hücre yardımcıları."""

from __future__ import annotations

import csv
import io
import logging
import re
import warnings
from collections.abc import Sequence
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from bank2luca.models import TWO_DP
from bank2luca.text_safety import clean_doc_no


def quantize_money(value: Decimal) -> Decimal:
    """Tutarı 2 ondalık haneye (`ROUND_HALF_UP`) yuvarlar."""
    return value.quantize(TWO_DP, rounding=ROUND_HALF_UP)


logger = logging.getLogger(__name__)

TURKISH_FOLD_MAP = str.maketrans(
    {
        "ç": "c",
        "Ç": "c",
        "ğ": "g",
        "Ğ": "g",
        "ı": "i",
        "I": "i",
        "İ": "i",
        "ö": "o",
        "Ö": "o",
        "ş": "s",
        "Ş": "s",
        "ü": "u",
        "Ü": "u",
    }
)

MOJIBAKE_TR_MAP = str.maketrans(
    {
        "Þ": "Ş",
        "þ": "ş",
        "Ý": "İ",
        "ý": "ı",
        "Ð": "Ğ",
        "ð": "ğ",
    }
)


def repair_turkish_mojibake(text: str) -> str:
    """UTF-8 içine sızmış `cp1254 -> latin-1` Türkçe mojibake karakterlerini onarır."""
    if not any(ch in text for ch in "ÞþÝýÐð"):
        return text
    return text.translate(MOJIBAKE_TR_MAP)


FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
DEFAULT_DATE_FORMATS = (
    "%d.%m.%Y",
    "%d/%m/%Y",
    "%Y-%m-%d",
    "%d-%m-%Y",
    "%d.%m.%y",
    "%d/%m/%y",
)
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")
MULTI_SPACE_RE = re.compile(r"\s+")
CURRENCY_SUFFIX_RE = re.compile(r"\b(TL|TRY|EUR|USD|GBP|CHF)\b|₺|€|\$|£", re.IGNORECASE)
LEADING_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4})")
PDF_DATE_TOKEN_RE = re.compile(r"^\d{2}[./-]\d{2}[./-]\d{4}(?:\s+\d{2}:\d{2}(?::\d{2})?)?$")
DOT4_AMOUNT_RE = re.compile(r"^[+-]?\d+\.\d{3,4}$")


def normalize_header(value: Any) -> str:
    """Sütun başlığını Türkçe karakterlerden arındırılmış küçük harf anahtara çevirir."""
    if value is None:
        return ""
    text = str(value).replace("\xa0", " ").translate(TURKISH_FOLD_MAP).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return MULTI_SPACE_RE.sub(" ", text).strip()


def fold_turkish(text: str) -> str:
    """Metni eşleştirme için Türkçe aksansız küçük harfe dönüştürür."""
    cleaned = text.replace("\xa0", " ").translate(TURKISH_FOLD_MAP).lower()
    return MULTI_SPACE_RE.sub(" ", cleaned).strip()


def safe_cell(value: Any) -> Any:
    """Excel formül enjeksiyonuna ve kontrol karakterlerine karşı hücre değerini temizler."""
    if value is None or isinstance(value, (int, float, Decimal, date, datetime, bool)):
        return value
    text = CONTROL_CHAR_RE.sub(" ", str(value))
    if text and text[0] in FORMULA_PREFIXES:
        return f"'{text}"
    return text


def parse_date(
    value: Any,
    formats: Sequence[str] = DEFAULT_DATE_FORMATS,
) -> date | None:
    """datetime, date veya çeşitli Türkçe/ISO tarih metinlerini `date` nesnesine çevirir."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).replace("\xa0", " ").strip()
    if not raw:
        return None
    date_part = raw.split(" ", 1)[0].split("T", 1)[0]
    match = LEADING_DATE_RE.match(date_part)
    if match:
        date_part = match.group(1)
    for fmt in formats:
        try:
            return datetime.strptime(date_part, fmt).date()
        except ValueError:
            continue
    return None


def _normalize_numeric_text(text: str, *, allow_thousands_dot: bool = True) -> str:
    """Türkçe veya uluslararası sayı metnini `Decimal` uyumlu dizeye dönüştürür."""
    cleaned = CURRENCY_SUFFIX_RE.sub("", text.replace("\xa0", " "))
    cleaned = cleaned.replace(" ", "")
    if not cleaned:
        return ""
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            return cleaned.replace(".", "").replace(",", ".")
        return cleaned.replace(",", "")
    if "," in cleaned:
        if cleaned.count(",") == 1 and 1 <= len(cleaned.split(",", 1)[1]) <= 8:
            return cleaned.replace(",", ".")
        return cleaned.replace(",", "")
    if cleaned.count(".") > 1:
        return cleaned.replace(".", "")
    if allow_thousands_dot and cleaned.count(".") == 1 and len(cleaned.split(".", 1)[1]) == 3:
        # 1.250 gibi binlik ayırıcı olma ihtimali (kesirli tutarlarda genelde 2 hane kullanılır)
        integer_part = cleaned.split(".", 1)[0].lstrip("+-")
        if integer_part and integer_part != "0":
            return cleaned.replace(".", "")
    return cleaned


def parse_turkish_decimal(
    value: Any,
    default: Decimal | None = None,
    *,
    allow_thousands_dot: bool = True,
) -> Decimal | None:
    """Türkçe sayı biçimini (`1.234,56`, `-850,00`, `(100,00)`) `Decimal` olarak ayrıştırır."""
    if value is None or isinstance(value, bool):
        return default
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    raw = str(value).strip()
    if not raw or raw in ("-", "—"):
        return default
    negative = raw.startswith("(") and raw.endswith(")")
    if negative:
        raw = raw[1:-1].strip()
    normalized = _normalize_numeric_text(raw, allow_thousands_dot=allow_thousands_dot)
    if not normalized:
        return default
    try:
        amount = Decimal(normalized)
    except InvalidOperation:
        return default
    return -abs(amount) if negative else amount


def format_turkish_decimal(value: Decimal, places: int = 2) -> str:
    """`Decimal` değerini Türkçe biçimde (`1.234,56`) biçimlendirir."""
    quant = Decimal("1").scaleb(-places)
    rounded = value.quantize(quant)
    formatted = f"{rounded:,.{places}f}"
    return formatted.replace(",", "_").replace(".", ",").replace("_", ".")


def clean_reference(value: Any) -> str:
    """Evrak/referans numarasını bilimsel gösterim, `.0` ve SQL/XML eklerinden arındırır."""
    return clean_doc_no(value)


def _trim_incomplete_utf8_tail(sample: bytes) -> bytes:
    """64 KiB sınırında bölünmüş çok baytlı UTF-8 karakterinin eksik kuyruğunu kırpar."""
    if not sample or sample[-1] < 0x80:
        return sample
    idx = len(sample) - 1
    while idx >= 0 and (sample[idx] & 0xC0) == 0x80:
        idx -= 1
    if idx < 0:
        return sample
    lead = sample[idx]
    expected_len = 4 if lead >= 0xF0 else (3 if lead >= 0xE0 else (2 if lead >= 0xC0 else 1))
    if len(sample) - idx < expected_len:
        return sample[:idx]
    return sample


def detect_csv_encoding(path: Path, preferred: str = "utf-8-sig") -> str:
    """CSV dosyası için `utf-8-sig` veya `cp1254` kodlamasını belirler."""
    with path.open("rb") as handle:
        raw_sample = handle.read(65536)
    candidates = [preferred, "utf-8-sig", "cp1254"]
    seen: set[str] = set()
    for enc in candidates:
        if enc in seen:
            continue
        seen.add(enc)
        sample = _trim_incomplete_utf8_tail(raw_sample) if "utf-8" in enc.lower() else raw_sample
        try:
            sample.decode(enc)
            return enc
        except UnicodeDecodeError:
            continue
    return "cp1254"


def detect_csv_delimiter(sample_text: str, preferred: str = ";") -> str:
    """İlk satırlardan CSV ayırıcısını (`;`, `,`, `\\t`) tahmin eder."""
    lines = [line for line in sample_text.splitlines()[:10] if line.strip()]
    if not lines:
        return preferred
    candidates = [preferred, ";", ",", "\t"]
    best = preferred
    best_score = -1
    for delim in candidates:
        counts = [line.count(delim) for line in lines]
        score = sum(counts)
        if score > best_score and max(counts) > 0:
            best = delim
            best_score = score
    return best


def _decode_csv_text(path: Path, chosen_encoding: str) -> str:
    raw_bytes = path.read_bytes()
    decoded: str
    try:
        decoded = raw_bytes.decode(chosen_encoding)
    except UnicodeDecodeError:
        if "utf-8" in chosen_encoding.lower():
            try:
                decoded = raw_bytes.decode("cp1254")
            except UnicodeDecodeError:
                decoded = raw_bytes.decode(chosen_encoding, errors="replace")
        else:
            decoded = raw_bytes.decode(chosen_encoding, errors="replace")
        rep_count = decoded.count("\ufffd")
        if rep_count > 0:
            logger.warning(
                "CSV kodlama uyarısı (%s): %d karakter yerine koyma (\ufffd) ile okundu.",
                path.name,
                rep_count,
            )
    return decoded.replace("\r\n", "\n").replace("\r", "\n")


def read_csv_rows(
    path: Path,
    encoding: str = "utf-8-sig",
    delimiter: str | None = None,
) -> list[list[str]]:
    """CSV dosyasını `utf-8-sig`/`cp1254` algılamasıyla ham satır listesi olarak okur."""
    chosen_encoding = detect_csv_encoding(path, preferred=encoding)
    raw_text = repair_turkish_mojibake(_decode_csv_text(path, chosen_encoding))
    chosen_delim = delimiter or detect_csv_delimiter(raw_text)
    first_non_empty = next((ln for ln in raw_text.splitlines() if ln.strip()), "")
    if delimiter and first_non_empty and first_non_empty.count(delimiter) == 0:
        chosen_delim = detect_csv_delimiter(raw_text, preferred=delimiter)
    reader = csv.reader(io.StringIO(raw_text, newline=""), delimiter=chosen_delim)
    return [[cell.strip() for cell in row] for row in reader if any(cell.strip() for cell in row)]


def _read_sheet_rows(ws: Any) -> list[list[Any]]:
    ws.reset_dimensions()
    rows: list[list[Any]] = []
    for row in ws.iter_rows(values_only=True):
        if any(cell is not None and str(cell).strip() != "" for cell in row):
            rows.append(list(row))
    return rows


def read_xlsx_rows(path: Path, sheet_name: str | None = None) -> list[list[Any]]:
    """XLSX dosyasını `openpyxl` read-only modda (`reset_dimensions`) ham satır olarak okur."""
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="Workbook contains no default style.*",
            category=UserWarning,
        )
        wb = load_workbook(filename=path, read_only=True, data_only=True)
        try:
            ws = wb[sheet_name] if sheet_name and sheet_name in wb.sheetnames else wb.active
            if ws is None:
                return []
            return _read_sheet_rows(ws)
        finally:
            wb.close()


def read_xlsx_all_sheets(
    path: Path,
    *,
    data_only: bool = True,
) -> list[tuple[str, list[list[Any]]]]:
    """XLSX dosyasındaki tüm sayfaları `(sheet_name, rows)` listesi olarak okur."""
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="Workbook contains no default style.*",
            category=UserWarning,
        )
        wb = load_workbook(filename=path, read_only=True, data_only=data_only)
        try:
            sheets: list[tuple[str, list[list[Any]]]] = []
            for name in wb.sheetnames:
                ws = wb[name]
                rows = _read_sheet_rows(ws)
                if rows:
                    sheets.append((name, rows))
            return sheets
        finally:
            wb.close()


def read_tabular_rows(
    path: Path,
    encoding: str = "utf-8-sig",
    delimiter: str | None = None,
    sheet_name: str | None = None,
) -> list[list[Any]]:
    """Uzantıya göre CSV veya XLSX dosyasını ham satır listesi olarak okur."""
    suffix = path.suffix.lower()
    if suffix in (".csv", ".txt"):
        return read_csv_rows(path, encoding=encoding, delimiter=delimiter)
    if suffix in (".xlsx", ".xlsm"):
        return read_xlsx_rows(path, sheet_name=sheet_name)
    raise ValueError(f"Desteklenmeyen tablo uzantısı: {path.suffix!r} ({path.name})")


def find_header_row(
    rows: Sequence[Sequence[Any]],
    alias_groups: Sequence[Sequence[str]],
    min_matches: int = 2,
    max_scan: int = 40,
) -> tuple[int, list[str]] | None:
    """En çok başlık eşleşmesi sağlayan satır indeksini ve normalize başlıklarını bulur."""
    normalized_groups = [[normalize_header(alias) for alias in grp] for grp in alias_groups]
    best_idx = -1
    best_score = 0
    best_headers: list[str] = []

    for idx, row in enumerate(rows[:max_scan]):
        headers = [normalize_header(cell) for cell in row]
        score = 0
        for group in normalized_groups:
            if any(alias and any(alias == h or alias in h for h in headers) for alias in group):
                score += 1
        if score > best_score:
            best_score = score
            best_idx = idx
            best_headers = headers

    if best_idx >= 0 and best_score >= min_matches:
        return best_idx, best_headers
    return None


def map_header_indices(
    headers: Sequence[str],
    column_aliases: dict[str, Sequence[str]],
) -> dict[str, int]:
    """Normalize edilmiş başlıklarda her mantıksal alanın ilk sütun indeksini bulur."""
    mapping: dict[str, int] = {}
    used: set[int] = set()
    for field_name, aliases in column_aliases.items():
        norm_aliases = [normalize_header(a) for a in aliases if a]
        found = _find_exact_or_partial(headers, norm_aliases, used)
        if found is not None:
            mapping[field_name] = found
            used.add(found)
    return mapping


def _find_exact_or_partial(
    headers: Sequence[str],
    norm_aliases: Sequence[str],
    used: set[int],
) -> int | None:
    for alias in norm_aliases:
        for idx, hdr in enumerate(headers):
            if idx not in used and hdr == alias:
                return idx
    for alias in norm_aliases:
        for idx, hdr in enumerate(headers):
            if idx not in used and alias and alias in hdr:
                return idx
    return None
