"""Alt klasör tarama ve GİB e-Defter ZIP keşfi için sentetik testler."""

from __future__ import annotations

import zipfile
from pathlib import Path

from openpyxl import Workbook

from bank2luca.auto_discover import discover_directory

SYNTHETIC_YEVMIYE_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
            xmlns:gl-cor="http://www.xbrl.org/int/gl/cor/2006-10-25">
  <gl-cor:accountingEntries>
    <gl-cor:entryHeader>
      <gl-cor:entryNumber>1</gl-cor:entryNumber>
      <gl-cor:enteredDate>2026-12-01</gl-cor:enteredDate>
      <gl-cor:entryComment>Sentetik Yevmiye</gl-cor:entryComment>
    </gl-cor:entryHeader>
  </gl-cor:accountingEntries>
</xbrli:xbrl>
"""

SYNTHETIC_KEBIR_XML = b"""<?xml version="1.0" encoding="UTF-8"?>
<edefter:defter xmlns:edefter="http://www.edefter.gov.tr"/>
"""


def _write_sample_statement_xlsx(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["Tarih", "Açıklama", "Tutar", "Bakiye"])
    ws.append(["01.12.2026", "Sentetik Hareket", 100.0, 100.0])
    wb.save(path)


def test_discover_directory_scans_subdirs_and_ignores_hidden_and_outputs(tmp_path: Path) -> None:
    nested_stmt = tmp_path / "2026" / "aralik" / "banka_ekstre.xlsx"
    _write_sample_statement_xlsx(nested_stmt)

    # Derinlik > 3 olan dosya atlanmalı
    too_deep = tmp_path / "a" / "b" / "c" / "d" / "cok_derin.xlsx"
    _write_sample_statement_xlsx(too_deep)

    # Gizli klasörler (.bank2luca, .git) ve __pycache__ yoksayılmalı
    _write_sample_statement_xlsx(tmp_path / ".bank2luca" / "hidden_stmt.xlsx")
    _write_sample_statement_xlsx(tmp_path / ".git" / "git_stmt.xlsx")
    _write_sample_statement_xlsx(tmp_path / "__pycache__" / "cache_stmt.xlsx")

    # Kendi ürettiğimiz *_luca.xlsx ve *_inceleme.xlsx çıktıları banka ekstresi sayılmamalı
    _write_sample_statement_xlsx(tmp_path / "2026" / "banka_luca.xlsx")
    _write_sample_statement_xlsx(tmp_path / "2026" / "banka_inceleme.xlsx")

    discovered = discover_directory(tmp_path, max_depth=3)
    assert discovered.root == tmp_path.resolve()
    assert discovered.statements == [nested_stmt.resolve()]


def test_discover_directory_classifies_edefter_zip_and_skips_bad_zips(tmp_path: Path) -> None:
    edefter_dir = tmp_path / "edefter" / "2026-12"
    edefter_dir.mkdir(parents=True)

    # Geçerli Yevmiye ZIP (yanında Kebir ve Berat da var)
    yevmiye_zip = edefter_dir / "edefter_yevmiye_paketi.zip"
    with zipfile.ZipFile(yevmiye_zip, "w") as zf:
        zf.writestr("0000000000-202612-Y-000000.xml", SYNTHETIC_YEVMIYE_XML)
        zf.writestr("0000000000-202612-K-000000.xml", SYNTHETIC_KEBIR_XML)
        zf.writestr("0000000000-202612-YB-000000.xml", SYNTHETIC_KEBIR_XML)

    # Sadece Kebir ve Berat içeren ZIP -> edefter_zips içine alınmamalı
    only_kebir_zip = edefter_dir / "sadece_kebir.zip"
    with zipfile.ZipFile(only_kebir_zip, "w") as zf:
        zf.writestr("0000000000-202612-K-000000.xml", SYNTHETIC_KEBIR_XML)
        zf.writestr("0000000000-202612-KB-000000.xml", SYNTHETIC_KEBIR_XML)

    # Bozuk ZIP sessizce atlanmalı
    bad_zip = edefter_dir / "bozuk.zip"
    bad_zip.write_bytes(b"not a real zip archive")

    discovered = discover_directory(tmp_path, max_depth=3)
    assert discovered.edefter_zips == (yevmiye_zip.resolve(),)
    assert yevmiye_zip.resolve() in discovered.journal_files


def test_find_libreoffice_binary_cross_platform(
    tmp_path: Path,
    monkeypatch,
) -> None:
    from bank2luca import auto_discover

    # 1) Windows: PATH üzerinde soffice.com varsa öncelikli dönmeli
    monkeypatch.setattr(auto_discover.sys, "platform", "win32")
    monkeypatch.setattr(
        auto_discover.shutil,
        "which",
        lambda name: r"C:\Tools\soffice.com" if name == "soffice.com" else None,
    )
    assert auto_discover.find_libreoffice_binary() == r"C:\Tools\soffice.com"

    # 2) Windows: PATH boşsa ProgramFiles altındaki soffice.com bulunmalı
    monkeypatch.setattr(auto_discover.shutil, "which", lambda _name: None)
    prog_dir = tmp_path / "Program Files"
    soffice_com = prog_dir / "LibreOffice" / "program" / "soffice.com"
    soffice_com.parent.mkdir(parents=True)
    soffice_com.write_bytes(b"")
    monkeypatch.setenv("ProgramFiles", str(prog_dir))
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    assert auto_discover.find_libreoffice_binary() == str(soffice_com)

    # 3) macOS: /Applications/LibreOffice.app/Contents/MacOS/soffice bulunmalı
    monkeypatch.setattr(auto_discover.sys, "platform", "darwin")
    real_is_file = Path.is_file
    monkeypatch.setattr(
        Path,
        "is_file",
        lambda self: (
            True
            if str(self) == "/Applications/LibreOffice.app/Contents/MacOS/soffice"
            else real_is_file(self)
        ),
    )
    assert (
        auto_discover.find_libreoffice_binary()
        == "/Applications/LibreOffice.app/Contents/MacOS/soffice"
    )

    # 4) Linux: LibreOffice yoksa None ve açıklayıcı uyarı dönmeli
    monkeypatch.setattr(auto_discover.sys, "platform", "linux")
    assert auto_discover.find_libreoffice_binary() is None
    xls = tmp_path / "eski.xls"
    xls.write_bytes(b"dummy")
    converted, notes = auto_discover.convert_xls_files(tmp_path)
    assert converted == []
    assert any("LibreOffice bulunamadı" in note for note in notes)
