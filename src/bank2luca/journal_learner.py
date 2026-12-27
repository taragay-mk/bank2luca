"""GİB e-Defter XML/ZIP ve Luca Yevmiye XLSX dosyalarından hesap eşleştirmesi öğrenimi."""

from __future__ import annotations

import io
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import defaultdict
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from bank2luca.memory import MemoryStore
from bank2luca.models import JournalEntry
from bank2luca.tabular import (
    find_header_row,
    map_header_indices,
    parse_date,
    parse_turkish_decimal,
    read_xlsx_rows,
)

YEVMİYE_ALIASES: dict[str, tuple[str, ...]] = {
    "entry_no": ("fis no", "yevmiye no", "madde no", "evrak no"),
    "entry_date": ("fis tarihi", "yevmiye tarihi", "tarih"),
    "description": ("detay aciklama", "aciklama", "fis aciklama", "satir aciklama"),
    "account_code": ("hesap kodu", "kebir", "kod"),
    "account_name": ("hesap adi", "hesap ismi", "adi"),
    "debit": ("borc", "borc tutari", "debit"),
    "credit": ("alacak", "alacak tutari", "credit"),
}

EXCLUDED_EDEFTER_MARKERS = ("-K-", "-YB-", "-KB-")
EDEFTER_XML_SIGNATURES = (
    "<edefter:defter",
    "<gl-cor:accountingEntries",
    "accountingEntries",
    "<gl-cor:entryHeader",
)


def local_tag(tag: str) -> str:
    """XML etiketinden namespace önekini kaldırır."""
    return tag.rsplit("}", 1)[-1]


def find_child_text(element: ET.Element, target_name: str) -> str:
    """Eleman altındaki ilk eşleşen yerel etiket metnini döndürür."""
    for child in element.iter():
        if local_tag(child.tag) == target_name and child.text:
            return child.text.strip()
    return ""


def is_yevmiye_xml_member(name: str, head_bytes: bytes = b"") -> bool:
    """Dosya adı veya XML başlangıcına göre Yevmiye Defteri XML'i olup olmadığını belirler.

    Kebir (`-K-`) ve Berat (`-YB-`, `-KB-`) dosyaları açıkça hariç tutulur.
    """
    upper_name = Path(name).name.upper()
    if not upper_name.endswith(".XML"):
        return False
    if any(marker in upper_name for marker in EXCLUDED_EDEFTER_MARKERS):
        return False
    if "-Y-" in upper_name:
        return True
    if not head_bytes:
        return False
    head_text = head_bytes.decode("utf-8", errors="ignore")
    return any(sig in head_text for sig in EDEFTER_XML_SIGNATURES)


def read_edefter_xml_bytes(data: bytes) -> list[JournalEntry]:
    """Ham XML baytlarından GİB e-Defter Yevmiye kayıtlarını bellek içinde ayrıştırır."""
    root = ET.fromstring(data)
    entries: list[JournalEntry] = []

    for header in root.iter():
        if local_tag(header.tag) != "entryHeader":
            continue
        entry_no = find_child_text(header, "entryNumber") or "0"
        raw_date = find_child_text(header, "enteredDate") or find_child_text(header, "postingDate")
        entry_date = parse_date(raw_date) or date.today()
        header_comment = find_child_text(header, "entryComment")

        details = [el for el in header if local_tag(el.tag) == "entryDetail"]
        if not details:
            continue
        parsed_details = [_parse_xml_detail(el, header_comment) for el in details]
        codes = [item["code"] for item in parsed_details if item["code"]]

        for item in parsed_details:
            if not item["code"]:
                continue
            counterparts = tuple(sorted({c for c in codes if c != item["code"]}))
            entries.append(
                JournalEntry(
                    entry_no=entry_no,
                    entry_date=entry_date,
                    description=item["comment"] or header_comment,
                    account_code=item["code"],
                    account_name=item["name"],
                    debit=item["debit"],
                    credit=item["credit"],
                    counterpart_codes=counterparts,
                    source="edefter_xml",
                )
            )
    return entries


def read_edefter_xml(path: Path) -> list[JournalEntry]:
    """GİB e-Defter Yevmiye XML dosyasını `JournalEntry` listesi olarak okur."""
    return read_edefter_xml_bytes(path.read_bytes())


parse_edefter_xml = read_edefter_xml


def _read_yevmiye_from_zipfile(zf: zipfile.ZipFile, *, depth: int = 0) -> list[JournalEntry]:
    entries: list[JournalEntry] = []
    for info in zf.infolist():
        if info.is_dir():
            continue
        lower_name = info.filename.lower()
        if lower_name.endswith(".xml"):
            entries.extend(_read_xml_member(zf, info))
        elif depth == 0 and lower_name.endswith(".zip"):
            entries.extend(_read_nested_zip_member(zf, info))
    return entries


def _read_xml_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> list[JournalEntry]:
    try:
        data = zf.read(info)
    except (zipfile.BadZipFile, RuntimeError, OSError, zlib.error, NotImplementedError):
        return []
    if not is_yevmiye_xml_member(info.filename, data[:8192]):
        return []
    try:
        return read_edefter_xml_bytes(data)
    except ET.ParseError:
        return []


def _read_nested_zip_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo) -> list[JournalEntry]:
    try:
        nested_bytes = zf.read(info)
        with zipfile.ZipFile(io.BytesIO(nested_bytes)) as nested_zf:
            return _read_yevmiye_from_zipfile(nested_zf, depth=1)
    except (zipfile.BadZipFile, RuntimeError, OSError, zlib.error, NotImplementedError):
        return []


def read_edefter_zip(zip_path: Path) -> list[JournalEntry]:
    """ZIP içindeki GİB e-Defter Yevmiye XML'lerini diske açmadan bellekten okur."""
    try:
        with zipfile.ZipFile(zip_path) as zf:
            return _read_yevmiye_from_zipfile(zf, depth=0)
    except (zipfile.BadZipFile, RuntimeError, OSError, zlib.error, NotImplementedError):
        return []


def _parse_xml_detail(detail: ET.Element, fallback_comment: str) -> dict[str, Any]:
    code = find_child_text(detail, "accountMainID")
    name = find_child_text(detail, "accountMainDescription")
    comment = find_child_text(detail, "detailComment") or fallback_comment
    amount = parse_turkish_decimal(find_child_text(detail, "amount"), Decimal("0.00"))
    dc_code = find_child_text(detail, "debitCreditCode").upper()
    assert amount is not None
    debit = amount if dc_code in ("D", "B", "DEBIT", "BORC") else Decimal("0.00")
    credit = amount if dc_code in ("C", "A", "CREDIT", "ALACAK") else Decimal("0.00")
    return {
        "code": code,
        "name": name,
        "comment": comment,
        "debit": debit,
        "credit": credit,
    }


def parse_luca_yevmiye_xlsx(path: Path) -> list[JournalEntry]:
    """Luca Yevmiye XLSX çıktısını `JournalEntry` listesi olarak okur."""
    rows = read_xlsx_rows(path)
    header_info = find_header_row(
        rows,
        [YEVMİYE_ALIASES["account_code"], YEVMİYE_ALIASES["debit"], YEVMİYE_ALIASES["credit"]],
        min_matches=2,
    )
    if header_info is None:
        return []
    header_idx, headers = header_info
    mapping = map_header_indices(headers, YEVMİYE_ALIASES)
    if "account_code" not in mapping:
        return []

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row_num, row in enumerate(rows[header_idx + 1 :], start=1):
        parsed = _extract_yevmiye_row(row, mapping, row_num)
        if parsed is not None:
            grouped[parsed["entry_no"]].append(parsed)

    entries: list[JournalEntry] = []
    for entry_no, group in grouped.items():
        all_codes = [item["code"] for item in group]
        for item in group:
            counterparts = tuple(sorted({c for c in all_codes if c != item["code"]}))
            entries.append(
                JournalEntry(
                    entry_no=entry_no,
                    entry_date=item["date"],
                    description=item["description"],
                    account_code=item["code"],
                    account_name=item["name"],
                    debit=item["debit"],
                    credit=item["credit"],
                    counterpart_codes=counterparts,
                    source="luca_yevmiye_xlsx",
                )
            )
    return entries


def _cell(row: list[Any], idx: int | None) -> Any:
    if idx is None or idx >= len(row):
        return None
    return row[idx]


def _extract_yevmiye_row(
    row: list[Any],
    mapping: dict[str, int],
    fallback_no: int,
) -> dict[str, Any] | None:
    raw_code = _cell(row, mapping.get("account_code"))
    if raw_code is None:
        return None
    code = str(raw_code).strip()
    if not code or not code[0].isdigit():
        return None
    raw_no = _cell(row, mapping.get("entry_no"))
    entry_no = (
        str(raw_no).strip() if raw_no is not None and str(raw_no).strip() else str(fallback_no)
    )
    entry_date = parse_date(_cell(row, mapping.get("entry_date"))) or date.today()
    raw_desc = _cell(row, mapping.get("description"))
    raw_name = _cell(row, mapping.get("account_name"))
    debit = parse_turkish_decimal(_cell(row, mapping.get("debit")), Decimal("0.00")) or Decimal("0")
    credit = parse_turkish_decimal(_cell(row, mapping.get("credit")), Decimal("0.00")) or Decimal(
        "0"
    )
    return {
        "entry_no": entry_no,
        "date": entry_date,
        "description": str(raw_desc).strip() if raw_desc is not None else "",
        "code": code,
        "name": str(raw_name).strip() if raw_name is not None else "",
        "debit": debit,
        "credit": credit,
    }


def learn_from_entries(
    entries: list[JournalEntry],
    memory: MemoryStore,
    bank_prefix: str = "102",
) -> int:
    """Banka (`102*`) kayıtlarının karşı hesaplarını `MemoryStore` içine öğrenir."""
    learned = 0
    for entry in entries:
        if not entry.account_code.startswith(bank_prefix):
            continue
        if not entry.counterpart_codes:
            continue
        direction = "in" if entry.debit > 0 else "out"
        target_candidates = [c for c in entry.counterpart_codes if not c.startswith(bank_prefix)]
        counterpart = target_candidates[0] if target_candidates else entry.counterpart_codes[0]
        if entry.description and memory.learn(
            text=entry.description,
            account_code=counterpart,
            direction=direction,
            source=entry.source,
        ):
            learned += 1
    return learned


def learn_from_journal_file(
    path: Path,
    memory: MemoryStore,
    bank_prefix: str = "102",
    force: bool = False,
) -> dict[str, Any]:
    """e-Defter XML/ZIP veya Luca Yevmiye XLSX dosyasından hafızaya öğrenim yapar."""
    suffix = path.suffix.lower()
    if suffix == ".xml":
        kind = "edefter_xml"
        parser = read_edefter_xml
    elif suffix == ".zip":
        kind = "edefter_zip"
        parser = read_edefter_zip
    elif suffix in (".xlsx", ".xlsm"):
        kind = "luca_yevmiye_xlsx"
        parser = parse_luca_yevmiye_xlsx
    else:
        raise ValueError(f"Desteklenmeyen yevmiye dosya biçimi: {path.name}")

    if not force and memory.is_file_ingested(path, kind=kind):
        return {
            "path": path,
            "kind": kind,
            "skipped": True,
            "entries": 0,
            "learned": 0,
        }

    entries = parser(path)
    learned = learn_from_entries(entries, memory, bank_prefix=bank_prefix)
    memory.mark_file_ingested(
        path=path,
        kind=kind,
        row_count=len(entries),
        notes=f"learned={learned}",
    )
    return {
        "path": path,
        "kind": kind,
        "skipped": False,
        "entries": len(entries),
        "learned": learned,
    }
