"""Güvenlik sertleştirme testleri (XML DTD, ZIP boyutu, path traversal, URL, import)."""

from __future__ import annotations

import io
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import pytest

from bank2luca import auto_discover, llm_client, tcmb
from bank2luca.memory import MemoryStore
from bank2luca.safe_xml import parse_safe_xml, read_zip_member_capped
from bank2luca.workspace import WorkspacePaths, init_profile_file


def test_parse_safe_xml_blocks_dtd_and_entity_and_allows_valid() -> None:
    valid = parse_safe_xml(b"<root><item>ok</item></root>")
    assert valid.findtext("item") == "ok"

    billion_laughs = b'<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">]><lolz>&lol;</lolz>'
    with pytest.raises(ET.ParseError, match="DTD/ENTITY"):
        parse_safe_xml(billion_laughs)

    utf16_dtd = "<!DOCTYPE x []><x/>".encode("utf-16")
    with pytest.raises(ET.ParseError, match="DTD/ENTITY"):
        parse_safe_xml(utf16_dtd)


def test_read_zip_member_capped_rejects_oversized_member() -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("small.xml", b"<root/>")
        zf.writestr("big.xml", b"A" * 2048)
    buf.seek(0)

    with zipfile.ZipFile(buf, "r") as zf:
        assert read_zip_member_capped(zf, zf.getinfo("small.xml"), max_bytes=1024) == b"<root/>"
        with pytest.raises(ValueError, match="boyut"):
            read_zip_member_capped(zf, zf.getinfo("big.xml"), max_bytes=1024)


def test_default_tcmb_fetch_rejects_non_https_scheme() -> None:
    with pytest.raises(ValueError, match="https://"):
        tcmb.default_tcmb_fetch("http://www.tcmb.gov.tr/kurlar/today.xml")
    with pytest.raises(ValueError, match="https://"):
        tcmb.default_tcmb_fetch("file:///etc/passwd")


def test_init_profile_file_blocks_path_traversal(tmp_path: Path) -> None:
    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    for bad_name in ("../escape", "sub/profile", "..\\escape"):
        with pytest.raises(ValueError, match="Geçersiz profil adı"):
            init_profile_file(ws, bad_name)


def test_memory_import_ignores_invalid_counts_and_export_writes(tmp_path: Path) -> None:
    mem = MemoryStore()
    bad_json = tmp_path / "bad_mem.json"
    bad_json.write_text(
        '{"mappings": {"k1": {"counts": {"120.01.001": 2, "bad": "abc", "neg": -5, "b": true}, '
        '"directions": "not-a-dict"}}, "ingested_files": "not-a-dict"}',
        encoding="utf-8",
    )
    stats = mem.import_from(bad_json)
    assert stats["mappings"] == 1
    assert stats["ingested_files"] == 0
    assert mem.mappings["k1"]["counts"] == {"120.01.001": 2}

    out = tmp_path / "exported.json"
    mem.export_to(out)
    assert out.is_file()
    assert not out.with_suffix(".json.tmp").exists()


def test_ollama_start_uses_resolved_binary_path(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(llm_client.shutil, "which", lambda _name: "/usr/bin/ollama")
    monkeypatch.setattr(
        llm_client.subprocess,
        "Popen",
        lambda cmd, **_kwargs: calls.append(list(cmd)),
    )
    assert llm_client._start_ollama_serve() is True
    assert calls == [["/usr/bin/ollama", "serve"]]


def test_libreoffice_convert_handles_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    xls = tmp_path / "ekstre.xls"
    xls.write_bytes(b"fake")
    seen_timeout: list[object] = []

    def fake_run(_cmd: list[str], **kwargs: object) -> None:
        seen_timeout.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd="soffice", timeout=60)

    monkeypatch.setattr(auto_discover.subprocess, "run", fake_run)
    assert auto_discover._run_libreoffice_convert("/usr/bin/soffice", xls) is None
    assert seen_timeout == [60]
