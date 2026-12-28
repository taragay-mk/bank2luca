"""v0.6.5 son sertleştirme testleri (tamamen sentetik veri)."""

from __future__ import annotations

import io
import urllib.request
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

from bank2luca import auto_discover, tcmb
from bank2luca.memory import MemoryStore
from bank2luca.pdf_reader import parse_pdf_amount
from bank2luca.safe_xml import iter_zip_xml_members
from bank2luca.workspace import WorkspacePaths, init_profile_file


def test_tcmb_redirect_blocks_non_https_and_enforces_size_cap(monkeypatch) -> None:
    handler = tcmb._HttpsOnlyRedirectHandler()
    req = urllib.request.Request("https://www.tcmb.gov.tr/kurlar/today.xml")
    with pytest.raises(ValueError, match="https://"):
        handler.redirect_request(req, None, 302, "Found", {}, "http://example.com/x.xml")

    class _FakeResponse:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def read(self, n: int = -1) -> bytes:
            return self._payload if n < 0 else self._payload[:n]

        def __enter__(self) -> _FakeResponse:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _FakeOpener:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def open(self, _req, timeout: float = 5.0) -> _FakeResponse:
            return _FakeResponse(self._payload)

    monkeypatch.setattr(
        tcmb.urllib.request,
        "build_opener",
        lambda *_handlers: _FakeOpener(b"X" * 2048),
    )
    with pytest.raises(ValueError, match="boyut sınırını"):
        tcmb.default_tcmb_fetch("https://www.tcmb.gov.tr/kurlar/today.xml", max_bytes=1024)

    monkeypatch.setattr(
        tcmb.urllib.request,
        "build_opener",
        lambda *_handlers: _FakeOpener(b"<Tarih_Date/>"),
    )
    assert tcmb.default_tcmb_fetch("https://www.tcmb.gov.tr/kurlar/today.xml") == b"<Tarih_Date/>"


def test_safe_xml_zip_member_and_total_byte_budgets() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("a.xml", b"<root>1234567890</root>")
        zf.writestr("b.xml", b"<root>1234567890</root>")
        zf.writestr("c.xml", b"<root>1234567890</root>")
    buf.seek(0)
    with zipfile.ZipFile(buf) as zf, pytest.raises(ValueError, match="üye sayısı"):
        list(iter_zip_xml_members(zf, max_members=2))

    buf.seek(0)
    with zipfile.ZipFile(buf) as zf, pytest.raises(ValueError, match="toplam açılmış boyut"):
        list(iter_zip_xml_members(zf, max_total_bytes=30))


def test_memory_lookup_falls_back_to_secondary_open_account() -> None:
    mem = MemoryStore()
    mem.learn("örnek tedarikçi ödeme", "320.01.0001", source="rule")
    mem.learn("örnek tedarikçi ödeme", "320.01.0001", source="rule")
    mem.learn("örnek tedarikçi ödeme", "320.01.0002", source="rule")

    # En yüksek sayılı 320.01.0001 hariç tutulduğunda 320.01.0002 seçilmeli
    dec = mem.lookup(
        "örnek tedarikçi ödeme",
        direction="any",
        excluded_codes={"320.01.0001"},
    )
    assert dec is not None
    assert dec.account_code == "320.01.0002"

    # Hepsi hariç tutulduğunda None dönmeli
    assert (
        mem.lookup(
            "örnek tedarikçi ödeme",
            direction="any",
            excluded_codes={"320.01.0001", "320.01.0002"},
        )
        is None
    )


def test_auto_discover_unique_archive_path_prevents_overwrite(tmp_path: Path) -> None:
    xls = tmp_path / "ekstre.xls"
    xls.write_bytes(b"new")
    existing = tmp_path / "Converted_to_xlsx_ekstre.xls"
    existing.write_bytes(b"old-1")
    existing_2 = tmp_path / "Converted_to_xlsx_ekstre_2.xls"
    existing_2.write_bytes(b"old-2")

    archived = auto_discover._unique_archive_path(xls)
    assert archived.name == "Converted_to_xlsx_ekstre_3.xls"


def test_init_profile_file_atomic_write_leaves_no_tmp(tmp_path: Path) -> None:
    ws = WorkspacePaths.from_root(tmp_path)
    target = init_profile_file(ws, "ornek_profil", base_profile="standard", bank_account_code="102")
    assert target.is_file()
    assert not target.with_suffix(".toml.tmp").exists()
    content = target.read_text(encoding="utf-8")
    assert 'name = "ornek_profil"' in content
    assert 'bank_account_code = "102"' in content


def test_pdf_reader_precompiled_currency_suffix_parsing() -> None:
    assert parse_pdf_amount("-1.250,75 TRY") == Decimal("-1250.75")
    assert parse_pdf_amount("43562.5000 USD") == Decimal("43562.5000")
