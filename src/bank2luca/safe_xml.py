"""Güvenli XML ayrıştırma (DTD/ENTITY engelli) ve boyut sınırlı ZIP okuma yardımcıları."""

from __future__ import annotations

import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections.abc import Iterator

MAX_ZIP_MEMBER_BYTES = 64 * 1024 * 1024  # 64 MiB
MAX_ZIP_MEMBERS = 5000
MAX_ZIP_TOTAL_BYTES = 256 * 1024 * 1024  # 256 MiB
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


class _ZipLimitError(ValueError):
    """ZIP üye sayısı veya açılmış boyut sınırı aşıldığında fırlatılır."""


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
        raise _ZipLimitError(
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
                raise _ZipLimitError(
                    f"ZIP üyesi açılmış boyut sınırını aşıyor: {info.filename!r} (> {max_bytes})"
                )
            chunks.append(chunk)
    return b"".join(chunks)


def _consume_zip_budget(
    budget: list[int],
    *,
    max_members: int,
    max_total_bytes: int,
    added_members: int = 0,
    added_bytes: int = 0,
) -> None:
    budget[0] += added_members
    budget[1] += added_bytes
    if budget[0] > max_members:
        raise _ZipLimitError(f"ZIP üye sayısı sınırını aşıyor (> {max_members})")
    if budget[1] > max_total_bytes:
        raise _ZipLimitError(f"ZIP toplam açılmış boyut sınırını aşıyor (> {max_total_bytes} bayt)")


def _read_xml_member_data(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    *,
    max_bytes: int,
    head_bytes: int | None,
) -> bytes:
    if head_bytes is not None:
        with zf.open(info) as handle:
            return handle.read(head_bytes)
    return read_zip_member_capped(zf, info, max_bytes=max_bytes)


def iter_zip_xml_members(
    zf: zipfile.ZipFile,
    *,
    max_depth: int = 1,
    max_bytes: int = MAX_ZIP_MEMBER_BYTES,
    head_bytes: int | None = None,
    max_members: int = MAX_ZIP_MEMBERS,
    max_total_bytes: int = MAX_ZIP_TOTAL_BYTES,
    _budget: list[int] | None = None,
) -> Iterator[tuple[str, bytes]]:
    """ZIP içindeki (ve `max_depth` kadar iç içe ZIP'teki) XML üyelerini sınırlı üretir."""
    budget = _budget if _budget is not None else [0, 0]
    for info in zf.infolist():
        if info.is_dir():
            continue
        _consume_zip_budget(
            budget,
            max_members=max_members,
            max_total_bytes=max_total_bytes,
            added_members=1,
        )
        lower_name = info.filename.lower()
        if lower_name.endswith(".xml"):
            try:
                data = _read_xml_member_data(zf, info, max_bytes=max_bytes, head_bytes=head_bytes)
            except _ZIP_MEMBER_ERRORS:
                continue
            _consume_zip_budget(
                budget,
                max_members=max_members,
                max_total_bytes=max_total_bytes,
                added_bytes=len(data),
            )
            yield info.filename, data
        elif max_depth > 0 and lower_name.endswith(".zip"):
            try:
                nested_bytes = read_zip_member_capped(zf, info, max_bytes=max_bytes)
                _consume_zip_budget(
                    budget,
                    max_members=max_members,
                    max_total_bytes=max_total_bytes,
                    added_bytes=len(nested_bytes),
                )
                nested_io = io.BytesIO(nested_bytes)
                with zipfile.ZipFile(nested_io) as nested_zf:
                    yield from iter_zip_xml_members(
                        nested_zf,
                        max_depth=max_depth - 1,
                        max_bytes=max_bytes,
                        head_bytes=head_bytes,
                        max_members=max_members,
                        max_total_bytes=max_total_bytes,
                        _budget=budget,
                    )
            except _ZipLimitError:
                raise
            except _ZIP_MEMBER_ERRORS:
                continue
