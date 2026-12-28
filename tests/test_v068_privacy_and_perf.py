"""v0.6.8 gizlilik (KVKK/GDPR), performans ve kodlama/önbellek testleri."""

from __future__ import annotations

import logging
import os
import stat
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import pytest

from bank2luca import cli, pdf_reader
from bank2luca.booked_ledger import BookedEntry
from bank2luca.llm_client import (
    OllamaClient,
    _build_suggestion_prompt,
    validate_ollama_url,
)
from bank2luca.memory import MemoryStore
from bank2luca.models import AccountInfo, StatementRow
from bank2luca.normalization import mask_llm_pii
from bank2luca.tabular import read_csv_rows
from bank2luca.tcmb import TcmbRateClient
from bank2luca.virman_index import CrossStatementIndex, IntraCompanyTransferRegistry
from bank2luca.workspace import WorkspacePaths, atomic_write_text


def test_validate_ollama_url_blocks_insecure_or_unconsented_remote() -> None:
    assert validate_ollama_url("http://127.0.0.1:11434") == "http://127.0.0.1:11434"
    assert validate_ollama_url("http://localhost:11434/") == "http://localhost:11434"
    assert validate_ollama_url("http://[::1]:11434") == "http://[::1]:11434"

    with pytest.raises(ValueError, match="https://"):
        validate_ollama_url("http://ollama.example.invalid", allow_remote=True)

    with pytest.raises(ValueError, match="--allow-remote-llm"):
        validate_ollama_url("https://ollama.example.invalid", allow_remote=False)

    assert (
        validate_ollama_url("https://ollama.example.invalid/", allow_remote=True)
        == "https://ollama.example.invalid"
    )
    with pytest.raises(ValueError, match="--allow-remote-llm"):
        OllamaClient(base_url="https://ollama.example.invalid")


def test_llm_prompt_sanitizes_raw_description_and_masks_email_phone() -> None:
    raw = "TR120001000000000000000001 hesabından ahmet@example.com iletişim +90 532 111 22 33 ödeme"
    assert "[EMAIL]" in mask_llm_pii(raw)
    assert "[TEL]" in mask_llm_pii(raw)

    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 12, 1),
        description=raw,
        sanitized_description="",
        amount=Decimal("-100.00"),
        direction="out",
    )
    prompt = _build_suggestion_prompt(row, [AccountInfo(code="320.01.001", name="Örnek Cari")])
    assert "TR120001000000000000000001" not in prompt
    assert "ahmet@example.com" not in prompt
    assert "532 111 22 33" not in prompt
    assert "[EMAIL]" in prompt
    assert "[TEL]" in prompt


def test_atomic_write_text_sets_0600_on_posix(tmp_path: Path) -> None:
    target = tmp_path / "memory.json"
    atomic_write_text(target, '{"ok": true}')
    assert target.read_text(encoding="utf-8") == '{"ok": true}'
    if os.name == "posix":
        mode = stat.S_IMODE(target.stat().st_mode)
        assert mode == 0o600


def test_memory_forget_and_cli_dry_run(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    ws = WorkspacePaths.from_root(tmp_path)
    ws.ensure_dirs()
    store = MemoryStore(path=ws.memory_path)
    store.learn("ACME LOJİSTİK ÖDEME", "320.01.001", direction="out")
    store.learn("DİĞER TEDARİKÇİ", "320.01.002", direction="out")
    store.learn_bank_account("TR1111_ACME", "102.01.001")
    store.learn_bank_account("TR2222_OTHER", "102.01.002")
    store.save()

    assert cli.main(["forget", "acme", "--dry-run"]) == 0
    reloaded_dry = MemoryStore.load(ws.memory_path)
    assert len(reloaded_dry.mappings) == 2
    assert len(reloaded_dry.bank_map) == 2

    assert cli.main(["forget", "acme"]) == 0
    reloaded = MemoryStore.load(ws.memory_path)
    assert len(reloaded.mappings) == 1
    assert list(reloaded.bank_map) == ["TR2222_OTHER"]


def test_pdf_digital_check_short_circuits() -> None:
    calls = 0

    class _CountingPage:
        def __init__(self, text: str) -> None:
            self._text = text

        def extract_text(self) -> str:
            nonlocal calls
            calls += 1
            return self._text

    pages = [_CountingPage("A" * 100), _CountingPage("B" * 100), _CountingPage("C" * 100)]
    assert pdf_reader._has_sufficient_digital_text(pages, 40) is True
    assert calls == 1


def test_indexed_virman_lookup_preserves_round_trip_behavior() -> None:
    d = date(2026, 12, 1)
    idx = CrossStatementIndex()
    row_out = StatementRow(
        row_index=1,
        txn_date=d,
        description="Virman",
        amount=Decimal("-10000.00"),
        direction="out",
        currency="TRY",
    )
    row_in = StatementRow(
        row_index=1,
        txn_date=d,
        description="Virman",
        amount=Decimal("10000.00"),
        direction="in",
        currency="TRY",
    )
    idx.add_statement_rows("102.01.001", [row_out], source_file="a.xlsx")
    idx.add_booked_entries(
        [
            BookedEntry(
                account_code="102.01.002",
                entry_date=d,
                direction="in",
                amount_tl=Decimal("10000.00"),
                entry_no="F1",
                source_file="yev.xlsx",
            )
        ]
    )
    leg = idx.find_counter_leg("102.01.001", row_out)
    assert leg is not None and leg.bank_code == "102.01.002"
    assert idx.find_counter_leg("102.01.002", row_in) is not None

    reg = IntraCompanyTransferRegistry()
    assert (
        reg.check_and_register(
            txn_date=d,
            bank_code="102.01.001",
            counter_code="102.01.002",
            tl_amount=Decimal("5000.00"),
            source_file="a.xlsx",
            direction="out",
        )
        is None
    )
    # Reverse round-trip transfer is NOT a duplicate
    assert (
        reg.check_and_register(
            txn_date=d,
            bank_code="102.01.002",
            counter_code="102.01.001",
            tl_amount=Decimal("5000.00"),
            source_file="b.xlsx",
            direction="out",
        )
        is None
    )
    # Opposite receipt leg IS a duplicate
    assert reg.check_and_register(
        txn_date=d,
        bank_code="102.01.002",
        counter_code="102.01.001",
        tl_amount=Decimal("5000.00"),
        source_file="b.xlsx",
        direction="in",
    ) == ("a.xlsx", "102.01.001")
    assert (
        reg.find_opposite_102(
            txn_date=d,
            bank_code="102.01.002",
            tl_amount=Decimal("5000.00"),
        )
        == "102.01.001"
    )


def test_late_byte_cp1254_csv_fallback_and_corrupt_tcmb_warning(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    csv_path = tmp_path / "late_cp1254.csv"
    prefix = ("Tarih;Aciklama;Tutar\n" + "01.12.2026;ASCII;1,00\n" * 3000).encode("ascii")
    assert len(prefix) > 65536
    tail = "02.12.2026;Şirket ödemesi;10,00\n".encode("cp1254")
    csv_path.write_bytes(prefix + tail)

    rows = read_csv_rows(csv_path, encoding="utf-8-sig", delimiter=";")
    assert rows[-1][1] == "Şirket ödemesi"
    assert "\ufffd" not in rows[-1][1]

    bad_cache = tmp_path / "tcmb_rates_cache.json"
    bad_cache.write_text("{not-json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="bank2luca.tcmb"):
        TcmbRateClient(cache_path=bad_cache, dry_run=True)
    assert any("okunamadı" in rec.message for rec in caplog.records)


def test_memory_token_cache_and_shared_sha_cache(tmp_path: Path) -> None:
    store = MemoryStore()
    store.learn("ALPHA BETA GAMMA", "320.01.001")
    hit = store.lookup("ALPHA BETA GAMMA DELTA")
    assert hit is not None and hit.account_code == "320.01.001"
    assert "alpha beta gamma" in store._token_cache

    f = tmp_path / "sample.csv"
    f.write_text("a;b\n", encoding="utf-8")
    sha_cache: dict[Path, str] = {}
    mem = MemoryStore(sha_cache=sha_cache)
    with patch("bank2luca.memory.compute_file_sha256", return_value="abc123") as mock_hash:
        assert mem.is_file_ingested(f) is False
        mem.mark_file_ingested(f, kind="statement", row_count=1)
        assert mem.is_file_ingested(f, kind="statement") is True
    assert mock_hash.call_count == 1
