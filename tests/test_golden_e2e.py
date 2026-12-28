"""Anonimleştirilmiş golden-file uçtan uca `pytest` test paketi."""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from bank2luca import cli
from bank2luca.luca_writer import LUCA_HEADERS, MAX_ROWS_PER_SHEET, quantize_money
from bank2luca.tabular import read_xlsx_all_sheets
from golden.builders import (
    build_fx_eur_xlsx_statement,
    build_synthetic_mizan,
    build_try_420_rows_multisheet_statement,
    build_try_cp1254_csv_statement,
    build_try_multipage_pdf_statement,
    build_try_xlsx_statement,
    seed_tcmb_cache,
)

EXPECTED_DIR = Path(__file__).parent / "golden" / "expected"


def _forbid_network(_url: str, _timeout: float) -> bytes:
    raise AssertionError("Golden test sırasında ağ erişimi yapılmamalıdır.")


def _normalize_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        return f"{Decimal(str(value)):.8f}".rstrip("0").rstrip(".") or "0"
    if isinstance(value, Decimal):
        return f"{value:.8f}".rstrip("0").rstrip(".") or "0"
    return str(value)


def _snapshot_workbook(xlsx_path: Path) -> dict[str, list[list[str]]]:
    sheets = read_xlsx_all_sheets(xlsx_path, data_only=False)
    out: dict[str, list[list[str]]] = {}
    for sheet_name, rows in sheets:
        width = len(rows[0]) if rows else 0
        out[sheet_name] = [
            [_normalize_cell(cell) for cell in row] + [""] * max(0, width - len(row))
            for row in rows
        ]
    return out


def _seed_case(case: str, workspace: Path) -> None:
    build_synthetic_mizan(workspace / "mizan.xlsx")
    seed_tcmb_cache(workspace)
    if case == "try_xlsx":
        build_try_xlsx_statement(workspace / "try_ekstre.xlsx")
    elif case == "fx_eur_xlsx":
        build_fx_eur_xlsx_statement(workspace / "eur_ekstre.xlsx")
    elif case == "try_cp1254_csv":
        build_try_cp1254_csv_statement(workspace / "try_cp1254.csv")
    elif case == "try_multipage_pdf":
        build_try_multipage_pdf_statement(workspace / "try_ekstre.pdf")
    else:
        raise ValueError(f"Bilinmeyen golden senaryo: {case}")


@pytest.mark.parametrize(
    "case",
    ["try_xlsx", "fx_eur_xlsx", "try_cp1254_csv", "try_multipage_pdf"],
)
def test_golden_e2e_scenario(
    case: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _seed_case(case, tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("bank2luca.tcmb.default_tcmb_fetch", _forbid_network)

    cli_args = ["--no-llm"]
    if case != "fx_eur_xlsx":
        cli_args.append("--no-tcmb")
    assert cli.main(cli_args) == 0

    outputs = sorted((tmp_path / "output").glob("*_luca*.xlsx"))
    assert len(outputs) == 1
    luca_xlsx = outputs[0]
    assert cli.main(["verify", str(luca_xlsx)]) == 0

    actual = _snapshot_workbook(luca_xlsx)
    snapshot_path = EXPECTED_DIR / f"{case}.json"
    if os.environ.get("UPDATE_GOLDEN") == "1":
        EXPECTED_DIR.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_text(
            json.dumps(actual, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        assert snapshot_path.is_file()
        return

    expected = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert actual == expected


def _summarize_multisheet(snapshot: dict[str, list[list[str]]]) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    voucher_keys_by_sheet: dict[str, set[tuple[str, str]]] = {}
    for sheet_name, rows in snapshot.items():
        assert tuple(rows[0]) == LUCA_HEADERS
        data_rows = rows[1:]
        assert len(data_rows) <= MAX_ROWS_PER_SHEET
        debit_total = Decimal("0.00")
        credit_total = Decimal("0.00")
        voucher_keys: set[tuple[str, str]] = set()
        for row in data_rows:
            debit_total += quantize_money(Decimal(row[7] or "0"))
            credit_total += quantize_money(Decimal(row[8] or "0"))
            voucher_keys.add((row[1], row[4]))
        assert debit_total == credit_total
        voucher_keys_by_sheet[sheet_name] = voucher_keys
        summary[sheet_name] = {
            "row_count": len(data_rows),
            "voucher_count": len(voucher_keys),
            "total_debit": _normalize_cell(debit_total),
            "total_credit": _normalize_cell(credit_total),
            "first_row": data_rows[0],
            "last_row": data_rows[-1],
        }
    assert "Luca_Fis_01" in voucher_keys_by_sheet
    assert "Luca_Fis_02" in voucher_keys_by_sheet
    assert voucher_keys_by_sheet["Luca_Fis_01"].isdisjoint(voucher_keys_by_sheet["Luca_Fis_02"])
    return summary


def test_golden_try_420_rows_multisheet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    build_synthetic_mizan(tmp_path / "mizan.xlsx")
    seed_tcmb_cache(tmp_path)
    build_try_420_rows_multisheet_statement(tmp_path / "try_420.xlsx")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("bank2luca.tcmb.default_tcmb_fetch", _forbid_network)

    assert cli.main(["--no-llm", "--no-tcmb"]) == 0
    outputs = sorted((tmp_path / "output").glob("*_luca*.xlsx"))
    assert len(outputs) == 1
    luca_xlsx = outputs[0]
    assert cli.main(["verify", str(luca_xlsx)]) == 0

    summary = _summarize_multisheet(_snapshot_workbook(luca_xlsx))
    snapshot_path = EXPECTED_DIR / "try_420_rows_multisheet.json"
    if os.environ.get("UPDATE_GOLDEN") == "1":
        EXPECTED_DIR.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        assert snapshot_path.is_file()
        return

    expected = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert summary == expected
