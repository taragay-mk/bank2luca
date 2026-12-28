"""v0.6.11 muhasebe güvenliği regresyon testleri."""

from __future__ import annotations

import ast
from datetime import date
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook

from bank2luca.booked_ledger import (
    AMBIGUOUS_BOOKED_REASON,
    PRIOR_OUTPUT_BOOKED_REASON,
    BookedEntry,
    BookedLedgerIndex,
)
from bank2luca.luca_verifier import verify_luca_workbook
from bank2luca.luca_writer import quantize_money as writer_quantize_money
from bank2luca.models import StatementRow
from bank2luca.pipeline import run_statement_pipeline
from bank2luca.reversal_pairs import partition_reversal_pairs
from bank2luca.tabular import quantize_money as tabular_quantize_money
from bank2luca.workspace import WorkspacePaths, load_profile

BANK_CODE = "102.01.0001"


def _write_csv(path: Path, rows: list[tuple[str, str, str, str]]) -> None:
    lines = ["Tarih;Aciklama;Borc;Alacak;Ref"]
    for dt, desc, debit, credit, ref in rows:
        lines.append(f"{dt};{desc};{debit};{credit};{ref}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _read_review_rows(path: Path) -> list[dict[str, object]]:
    wb = load_workbook(path, data_only=True)
    ws = wb["Inceleme_Raporu"]
    raw_rows = list(ws.iter_rows(values_only=True))
    header_idx = next(i for i, r in enumerate(raw_rows) if r and r[0] == "Satır")
    headers = [str(h) for h in raw_rows[header_idx]]
    out: list[dict[str, object]] = []
    for row in raw_rows[header_idx + 1 :]:
        if not row or row[0] is None:
            continue
        out.append(dict(zip(headers, row, strict=False)))
    wb.close()
    return out


def test_overlapping_cumulative_statements_suppress_prior_output(tmp_path: Path) -> None:
    ws = WorkspacePaths.from_root(tmp_path)
    profile = load_profile("standard")

    stmt1 = tmp_path / "ekstre_v1.csv"
    _write_csv(
        stmt1,
        [("10.09.2026", "MUSTERI X TAHSILAT", "5.000,00", "", "REF-100")],
    )
    res1 = run_statement_pipeline(
        statement_path=stmt1,
        profile=profile,
        workspace=ws,
        bank_account_code=BANK_CODE,
    )
    assert res1.voucher_line_count == 2
    assert verify_luca_workbook(res1.luca_output_path).ok

    stmt2 = tmp_path / "ekstre_v2.csv"
    _write_csv(
        stmt2,
        [
            ("10.09.2026", "MUSTERI X TAHSILAT", "5.000,00", "", "REF-100"),
            ("11.09.2026", "YENI TEDARIKCI ODEME", "", "1.250,00", "REF-101"),
        ],
    )
    booked = BookedLedgerIndex.from_files(prior_output_dir=ws.output_dir)
    res2 = run_statement_pipeline(
        statement_path=stmt2,
        profile=profile,
        workspace=ws,
        bank_account_code=BANK_CODE,
        booked_ledger=booked,
    )
    assert res2.skipped_booked_count == 1
    assert res2.total_in_tl == Decimal("0.00")
    assert res2.total_out_tl == Decimal("1250.00")
    assert verify_luca_workbook(res2.luca_output_path).ok

    review_rows = _read_review_rows(res2.review_report_path)
    booked_rows = [r for r in review_rows if r["Kaynak"] == "booked"]
    assert len(booked_rows) == 1
    assert PRIOR_OUTPUT_BOOKED_REASON in str(booked_rows[0]["Gerekçe"])


def test_post_import_no_double_count_matching_and_reassigned_evrak_no() -> None:
    d = date(2026, 9, 10)
    # Case 1: matching (entry_date, evrak_no) skips prior entry completely
    idx_matched = BookedLedgerIndex()
    idx_matched.add_entry(
        BookedEntry(
            account_code=BANK_CODE,
            entry_date=d,
            direction="in",
            amount_tl=Decimal("5000.00"),
            entry_no="00042",
            evrak_no="EVR-1",
            source_file="yevmiye.xlsx",
            description="ATLAS LOJISTIK TAHSILAT",
        )
    )
    idx_matched.add_prior_output_entry(
        BookedEntry(
            account_code=BANK_CODE,
            entry_date=d,
            direction="in",
            amount_tl=Decimal("5000.00"),
            entry_no="1",
            evrak_no="EVR-1",
            source_file="prior_luca_fis.xlsx",
            description="ATLAS LOJISTIK TAHSILAT",
        )
    )
    assert len(idx_matched) == 1

    # Case 2: Luca reassigned voucher number (no matching key), max(auth, prior) still == 1
    idx_reassigned = BookedLedgerIndex()
    idx_reassigned.add_entry(
        BookedEntry(
            account_code=BANK_CODE,
            entry_date=d,
            direction="in",
            amount_tl=Decimal("5000.00"),
            entry_no="00099",
            source_file="edefter.xml",
            description="ATLAS LOJISTIK TAHSILAT",
        )
    )
    idx_reassigned.add_prior_output_entry(
        BookedEntry(
            account_code=BANK_CODE,
            entry_date=d,
            direction="in",
            amount_tl=Decimal("5000.00"),
            entry_no="1",
            evrak_no="BANK-001",
            source_file="prior_luca_fis.xlsx",
            description="ATLAS LOJISTIK TAHSILAT",
        )
    )
    assert len(idx_reassigned) == 1

    rows = [
        StatementRow(
            row_index=1,
            txn_date=d,
            description="ATLAS LOJISTIK TAHSILAT",
            amount=Decimal("5000.00"),
            direction="in",
            counterparty="ATLAS LOJISTIK",
        ),
        StatementRow(
            row_index=2,
            txn_date=d,
            description="BORSA METAL TAHSILAT",
            amount=Decimal("5000.00"),
            direction="in",
            counterparty="BORSA METAL",
        ),
    ]
    matched, ambiguous = idx_reassigned.resolve_booked_matches(BANK_CODE, rows)
    assert list(matched.keys()) == [0]
    assert matched[0].is_prior_output is False
    assert ambiguous == {}


def test_booked_payment_runs_before_next_day_refund_reversal_pairing(tmp_path: Path) -> None:
    ws = WorkspacePaths.from_root(tmp_path)
    profile = load_profile("standard")
    stmt = tmp_path / "booked_plus_refund.csv"
    _write_csv(
        stmt,
        [
            ("10.09.2026", "TEDARIKCI ALFA ODEME", "", "1.000,00", "REF-50"),
            ("11.09.2026", "TERS İŞLEM - TEDARIKCI ALFA ODEME", "1.000,00", "", "REF-50"),
        ],
    )
    # Without booked ledger, these two rows would cancel each other as a ±1 day reversal pair
    res_unbooked = run_statement_pipeline(
        statement_path=stmt,
        profile=profile,
        workspace=ws,
        bank_account_code=BANK_CODE,
        force=True,
        persist_memory=False,
    )
    assert res_unbooked.skipped_reversal_count == 2
    assert res_unbooked.total_in_tl == Decimal("0.00")

    booked = BookedLedgerIndex()
    booked.add_entry(
        BookedEntry(
            account_code=BANK_CODE,
            entry_date=date(2026, 9, 10),
            direction="out",
            amount_tl=Decimal("1000.00"),
            entry_no="00077",
            source_file="edefter.xml",
            description="TEDARIKCI ALFA ODEME",
        )
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=profile,
        workspace=ws,
        bank_account_code=BANK_CODE,
        booked_ledger=booked,
        force=True,
    )
    assert res.skipped_booked_count == 1
    assert res.skipped_reversal_count == 0
    assert res.total_in_tl == Decimal("1000.00")
    assert res.total_out_tl == Decimal("0.00")
    assert verify_luca_workbook(res.luca_output_path).ok


def test_same_amount_disambiguates_unique_counterparty(tmp_path: Path) -> None:
    ws = WorkspacePaths.from_root(tmp_path)
    profile = load_profile("standard")
    stmt = tmp_path / "alfa_beta.csv"
    _write_csv(
        stmt,
        [
            ("10.09.2026", "ALFA LTD ODEME", "", "400,00", "R-1"),
            ("10.09.2026", "BETA LTD ODEME", "", "400,00", "R-2"),
        ],
    )
    booked = BookedLedgerIndex()
    booked.add_entry(
        BookedEntry(
            account_code=BANK_CODE,
            entry_date=date(2026, 9, 10),
            direction="out",
            amount_tl=Decimal("400.00"),
            entry_no="00123",
            source_file="yevmiye.xlsx",
            counter_account_name="BETA LTD",
        )
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=profile,
        workspace=ws,
        bank_account_code=BANK_CODE,
        booked_ledger=booked,
    )
    assert res.skipped_booked_count == 1
    assert res.total_out_tl == Decimal("400.00")

    review_rows = _read_review_rows(res.review_report_path)
    booked_rows = [r for r in review_rows if r["Kaynak"] == "booked"]
    active_rows = [r for r in review_rows if r["Kaynak"] != "booked"]
    assert len(booked_rows) == 1
    assert "BETA" in str(booked_rows[0]["Açıklama (Temiz)"]).upper()
    assert len(active_rows) == 1
    assert "ALFA" in str(active_rows[0]["Açıklama (Temiz)"]).upper()
    assert AMBIGUOUS_BOOKED_REASON not in str(active_rows[0]["Gerekçe"])


def test_same_amount_ambiguous_tie_keeps_both_rows_for_review(tmp_path: Path) -> None:
    ws = WorkspacePaths.from_root(tmp_path)
    profile = load_profile("standard")
    stmt = tmp_path / "ambiguous_tie.csv"
    _write_csv(
        stmt,
        [
            ("10.09.2026", "ODEME", "", "400,00", "R-10"),
            ("10.09.2026", "ODEME", "", "400,00", "R-11"),
        ],
    )
    booked = BookedLedgerIndex()
    booked.add_entry(
        BookedEntry(
            account_code=BANK_CODE,
            entry_date=date(2026, 9, 10),
            direction="out",
            amount_tl=Decimal("400.00"),
            entry_no="00124",
            source_file="muavin.xlsx",
            description="",
        )
    )
    res = run_statement_pipeline(
        statement_path=stmt,
        profile=profile,
        workspace=ws,
        bank_account_code=BANK_CODE,
        booked_ledger=booked,
    )
    assert res.skipped_booked_count == 0
    assert res.total_out_tl == Decimal("800.00")

    review_rows = _read_review_rows(res.review_report_path)
    assert len(review_rows) == 2
    for row in review_rows:
        assert row["İnceleme Gerekli"] == "EVET"
        assert AMBIGUOUS_BOOKED_REASON in str(row["Gerekçe"])


def test_layering_modules_do_not_import_luca_writer() -> None:
    src_dir = Path(__file__).resolve().parent.parent / "src" / "bank2luca"
    for name in ("booked_ledger.py", "reversal_pairs.py", "virman_index.py"):
        tree = ast.parse((src_dir / name).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.endswith("luca_writer"), (
                    f"{name} must not import {node.module}"
                )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.endswith("luca_writer"), (
                        f"{name} must not import {alias.name}"
                    )
    assert writer_quantize_money is tabular_quantize_money


def test_reversal_pair_reason_mentions_plus_minus_one_day() -> None:
    d1, d2 = date(2026, 9, 10), date(2026, 9, 11)
    out_row = StatementRow(
        row_index=1,
        txn_date=d1,
        description="ALFA ODEME",
        amount=Decimal("250.00"),
        direction="out",
        counterparty="ALFA LTD",
        reference="REF-9",
    )
    rev_row = StatementRow(
        row_index=2,
        txn_date=d2,
        description="TERS İŞLEM - ALFA ODEME",
        amount=Decimal("250.00"),
        direction="in",
        counterparty="ALFA LTD",
        reference="REF-9",
    )
    pending, skipped = partition_reversal_pairs([out_row, rev_row], BANK_CODE)
    assert pending == []
    assert len(skipped) == 2
    assert "±1 gün" in skipped[0][1].reason
    assert "Aynı gün" not in skipped[0][1].reason
