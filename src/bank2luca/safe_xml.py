"""Güvenli XML ayrıştırma (DTD/ENTITY engelli) ve boyut sınırlı ZIP okuma yardımcıları."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
import zipfile

MAX_ZIP_MEMBER_BYTES = 64 * 1024 * 1024  # 64 MiB
_CHUNK_SIZE = 1024 * 1024
_FORBIDDEN_XML_DECL_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)


def parse_safe_xml(data: bytes) -> ET.Element:
    """DTD ve ENTITY bildirimlerini reddederek XML baytlarını güvenli ayrıştırır."""
    probe = data.replace(b"\x00", b"")
    if _FORBIDDEN_XML_DECL_RE.search(probe):
        raise ET.ParseError("XML DTD/ENTITY declarations are forbidden")
    return ET.fromstring(data)


def read_zip_member_capped(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_bytes: int = MAX_ZIP_MEMBER_BYTES,
) -> bytes:
    """ZIP üyesini sıkıştırılmamış boyut sınırını aşmadan akışlı olarak okur."""
    if info.file_size > max_bytes:
        raise ValueError(
            f"ZIP üyesi boyut sınırını aşıyor: {info.filename!r} "
            f"({info.file_size} > {max_bytes} bayt)"
        )
    chunks: list[bytes] = []
    total = 0
    with zf.open(info) as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(
                    f"ZIP üyesi açılmış boyut sınırını aşıyor: {info.filename!r} (> {max_bytes})"
                )
            chunks.append(chunk)
    return b"".join(chunks)
