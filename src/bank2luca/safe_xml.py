"""Güvenli XML ayrıştırma (DTD/ENTITY engelli) ve boyut sınırlı ZIP okuma yardımcıları."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator

MAX_ZIP_MEMBER_BYTES = 64 * 1024 * 1024  # 64 MiB
_CHUNK_SIZE = 1024 * 1024
_FORBIDDEN_XML_DECL_RE = re.compile(rb"<!\s*(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_ZIP_MEMBER_ERRORS = (
    zipfile.BadZipFile,
    RuntimeError,
    OSError,
    ValueError,
    zlib.error,
    NotImplementedError,
)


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


def iter_zip_xml_members(
    zf: zipfile.ZipFile,
    *,
    max_depth: int = 1,
    max_bytes: int = MAX_ZIP_MEMBER_BYTES,
    head_bytes: int | None = None,
) -> Iterator[tuple[str, bytes]]:
    """ZIP içindeki (ve `max_depth` kadar iç içe ZIP'teki) XML üyelerini boyut sınırlı üretir."""
    for info in zf.infolist():
        if info.is_dir():
            continue
        lower_name = info.filename.lower()
        if lower_name.endswith(".xml"):
            try:
                if head_bytes is not None:
                    with zf.open(info) as handle:
                        data = handle.read(head_bytes)
                else:
                    data = read_zip_member_capped(zf, info, max_bytes=max_bytes)
            except _ZIP_MEMBER_ERRORS:
                continue
            yield info.filename, data
        elif max_depth > 0 and lower_name.endswith(".zip"):
            try:
                nested_bytes = read_zip_member_capped(zf, info, max_bytes=max_bytes)
                with zipfile.ZipFile(io.BytesIO(nested_bytes)) as nested_zf:
                    yield from iter_zip_xml_members(
                        nested_zf,
                        max_depth=max_depth - 1,
                        max_bytes=max_bytes,
                        head_bytes=head_bytes,
                    )
            except _ZIP_MEMBER_ERRORS:
                continue
