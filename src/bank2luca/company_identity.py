"""Aktif şirket kimliği tespiti ve klasör içi yabancı şirket ekstresi koruması."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from bank2luca.auto_discover import DiscoveredFiles
from bank2luca.journal_learner import is_yevmiye_xml_member, local_tag
from bank2luca.normalization import extract_core_company_tokens
from bank2luca.pdf_reader import OWN_COMPANY_RE, read_pdf_first_page_text
from bank2luca.sanitizer import extract_own_company_name
from bank2luca.tabular import fold_turkish, read_tabular_rows

VKN_RE = re.compile(r"\b(\d{10,11})\b")
ZIP_READ_ERRORS = (OSError, zipfile.BadZipFile, RuntimeError, zlib.error, KeyError, ValueError)
TABULAR_READ_ERRORS = (OSError, ValueError, KeyError, zipfile.BadZipFile)


@dataclass(frozen=True)
class CompanyIdentity:
    """Klasör için tespit edilen aktif şirket kimliği."""

    name: str
    core_tokens: frozenset[str]
    vkn: str = ""
    source: str = ""


def is_clearly_different_company(candidate: str, identity: CompanyIdentity) -> bool:
    """Aday unvan gerçek bir firma/kişi adına benziyorsa ve aktif şirketle çelişiyorsa True."""
    c_tokens = extract_core_company_tokens(candidate)
    if len(c_tokens) < 2 or not identity.core_tokens:
        return False
    return len(c_tokens & identity.core_tokens) == 0


def _extract_entity_from_xml_bytes(data: bytes) -> tuple[str, str]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return "", ""
    name = ""
    vkn = ""
    for el in root.iter():
        tag = local_tag(el.tag)
        if tag in ("entityName", "legalName", "organizationName") and el.text and not name:
            name = el.text.strip()
        if tag == "uniqueID" and el.text and not vkn:
            m = VKN_RE.search(el.text)
            if m:
                vkn = m.group(1)
        if name and vkn:
            break
    if not name:
        for el in root.iter():
            if local_tag(el.tag) == "organizationIdentifiers" and el.text:
                m = VKN_RE.search(el.text)
                if m and not vkn:
                    vkn = m.group(1)
    return name, vkn


def _identity_from_edefter(discovered: DiscoveredFiles) -> CompanyIdentity | None:
    for xml_path in discovered.journals_xml:
        try:
            name, vkn = _extract_entity_from_xml_bytes(xml_path.read_bytes())
        except OSError:
            continue
        tokens = extract_core_company_tokens(name)
        if tokens:
            return CompanyIdentity(name=name, core_tokens=tokens, vkn=vkn, source="edefter_xml")
    for zip_path in discovered.edefter_zips:
        ident = _identity_from_edefter_zip(zip_path)
        if ident is not None:
            return ident
    return None


def _identity_from_zip_member(filename: str, data: bytes) -> CompanyIdentity | None:
    if not is_yevmiye_xml_member(filename, data[:8192]):
        return None
    name, vkn = _extract_entity_from_xml_bytes(data)
    tokens = extract_core_company_tokens(name)
    if not tokens:
        return None
    return CompanyIdentity(name=name, core_tokens=tokens, vkn=vkn, source="edefter_zip")


def _identity_from_edefter_zip(zip_path: Path) -> CompanyIdentity | None:
    try:
        with zipfile.ZipFile(zip_path) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                low = info.filename.lower()
                if low.endswith(".xml"):
                    ident = _identity_from_zip_member(info.filename, zf.read(info))
                    if ident is not None:
                        return ident
                elif low.endswith(".zip"):
                    with zipfile.ZipFile(io.BytesIO(zf.read(info))) as nzf:
                        for ninfo in nzf.infolist():
                            if not ninfo.is_dir() and ninfo.filename.lower().endswith(".xml"):
                                ident = _identity_from_zip_member(ninfo.filename, nzf.read(ninfo))
                                if ident is not None:
                                    return ident
    except ZIP_READ_ERRORS:
        return None
    return None


def extract_owner_from_tabular_header(path: Path) -> str:
    """XLSX/CSV üst bilgi satırlarından şirket unvanını çıkarır (Luca Mizan/Yevmiye dahil)."""
    try:
        rows = read_tabular_rows(path)
    except TABULAR_READ_ERRORS:
        return ""
    labeled = extract_own_company_name(rows)
    if labeled and extract_core_company_tokens(labeled):
        return labeled
    # Luca Mizan/Yevmiye: ilk 6 satırda genellikle tek başına firma unvanı bulunur
    skip_words = ("mizan", "yevmiye", "hesap kodu", "tarih", "genel toplam", "sayfa", "bakiye")
    for row in rows[:6]:
        non_empty = [str(c).strip() for c in row if c is not None and str(c).strip()]
        if not non_empty:
            continue
        first = non_empty[0]
        folded = fold_turkish(first)
        if any(w in folded for w in skip_words):
            continue
        if len(extract_core_company_tokens(first)) >= 2 and any(
            sfx in folded for sfx in ("a s", "ltd", "sti", "anonim", "limited", "san", "tic")
        ):
            return first
    return ""


def extract_statement_owner(path: Path) -> str:
    """`.xlsx`, `.csv` veya `.pdf` ekstresinin üst bilgisinden hesap sahibi adını çıkarır."""
    if path.suffix.lower() == ".pdf":
        text = read_pdf_first_page_text(path)
        if not text:
            return ""
        match = OWN_COMPANY_RE.search(text)
        if match:
            cand = match.group(1).strip(" :-")
            return cand if extract_core_company_tokens(cand) else ""
        return ""
    return extract_owner_from_tabular_header(path)


def detect_active_company(discovered: DiscoveredFiles) -> CompanyIdentity | None:
    """Öncelik sırasıyla e-Defter -> Yevmiye -> Mizan -> Ekstre çoğunluğundan şirket bulur."""
    ident = _identity_from_edefter(discovered)
    if ident is not None:
        return ident

    for journal_path in discovered.journals_xlsx:
        name = extract_owner_from_tabular_header(journal_path)
        tokens = extract_core_company_tokens(name)
        if tokens:
            return CompanyIdentity(name=name, core_tokens=tokens, source="luca_yevmiye")

    for chart_path in discovered.charts:
        name = extract_owner_from_tabular_header(chart_path)
        tokens = extract_core_company_tokens(name)
        if tokens:
            return CompanyIdentity(name=name, core_tokens=tokens, source="luca_mizan")

    counts: Counter[str] = Counter()
    display_map: dict[str, str] = {}
    for stmt in discovered.statements:
        name = extract_statement_owner(stmt)
        tokens = extract_core_company_tokens(name)
        if tokens:
            key = " ".join(sorted(tokens))
            counts[key] += 1
            display_map.setdefault(key, name)
    if counts:
        top_key, _ = counts.most_common(1)[0]
        top_name = display_map[top_key]
        return CompanyIdentity(
            name=top_name,
            core_tokens=extract_core_company_tokens(top_name),
            source="statement_majority",
        )
    return None


def find_foreign_company_statements(
    statements: list[Path],
    identity: CompanyIdentity | None,
) -> list[tuple[Path, str]]:
    """Aktif şirket kimliğiyle açıkça çelişen ekstre dosyalarını `(path, unvan)` döndürür."""
    if identity is None or not identity.core_tokens:
        return []
    foreign: list[tuple[Path, str]] = []
    for stmt in statements:
        owner = extract_statement_owner(stmt)
        if owner and is_clearly_different_company(owner, identity):
            foreign.append((stmt, owner))
    return foreign
