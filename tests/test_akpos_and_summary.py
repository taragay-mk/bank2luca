"""Mojibake onarımı, AKPOS KS: 3 bacaklı fiş, Akbank PDF notu ve token/süre özeti testleri."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from openpyxl import load_workbook

import bank2luca.cli as cli_mod
from bank2luca.auto_discover import discover_directory
from bank2luca.chart import ChartOfAccounts
from bank2luca.llm_client import OllamaClient
from bank2luca.models import AccountInfo
from bank2luca.pipeline import run_statement_pipeline
from bank2luca.rules_engine import extract_akpos_ks_amount
from bank2luca.tabular import parse_date, read_csv_rows, repair_turkish_mojibake
from bank2luca.workspace import WorkspacePaths, load_profile


def test_mojibake_repair_and_akpos_csv_reading(tmp_path: Path) -> None:
    assert repair_turkish_mojibake("Þube") == "Şube"
    assert repair_turkish_mojibake("Kullanýlabilir") == "Kullanılabilir"
    assert repair_turkish_mojibake("Tarih Aralýðý") == "Tarih Aralığı"
    assert parse_date("2026-08-08-03.18.49.288628") == date(2026, 8, 8)

    akpos = tmp_path / "akpos_mojibake.csv"
    akpos.write_text(
        "\n".join(
            [
                "Þube,0001,,",
                'Kullanýlabilir Bakiye,"1.000,00",,',
                "Tarih Aralýðý,01.08.2026 - 31.08.2026,,",
                "Tarih,Tutar,Bakiye,Açýklama",
                '2026-08-08-03.18.49.288628,"392,04","1.392,04",AKPOS PES ODE KS:7.96TL',
            ]
        ),
        encoding="utf-8-sig",
    )
    rows = read_csv_rows(akpos)
    assert rows[0][0] == "Şube"
    assert rows[1][0] == "Kullanılabilir Bakiye"
    assert rows[2][0] == "Tarih Aralığı"
    assert rows[3][3] == "Açıklama"


def test_akpos_ks_produces_3_leg_balanced_voucher_and_non_ks_produces_2_legs(
    tmp_path: Path,
) -> None:
    assert extract_akpos_ks_amount("002375137 YI-VS AKPOS PES ODE 20260808 KS:7.96TL") == Decimal(
        "7.96"
    )
    assert extract_akpos_ks_amount("AKPOS KS:1,234.56 TL") == Decimal("1234.56")
    assert extract_akpos_ks_amount("AKPOS KS:1.234,56 TL") == Decimal("1234.56")

    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.03.0001", name="AKBANK TL", currency="TRY"),
            AccountInfo(code="108.01.001", name="AKBANK POS ALACAKLARI", currency="TRY"),
            AccountInfo(code="770.01.005", name="POS KOMISYON GIDERI", currency="TRY"),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "akpos_sentetik.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih,Tutar,Bakiye,Açıklama",
                (
                    '2026-08-08-03.18.49.288628,"392,04","392,04",'
                    "002375137 YI-VS AKPOS PES ODE 20260808 KS:7.96TL"
                ),
                '2026-08-09-03.19.00.000000,"500,00","892,04",002375138 AKPOS PES ODE 20260809',
            ]
        ),
        encoding="utf-8-sig",
    )

    res = run_statement_pipeline(
        statement_path=stmt,
        profile=load_profile("akpos_csv", workspace=ws_paths),
        workspace=ws_paths,
        bank_account_code="102.03.0001",
    )
    assert res.layer_counts["RULE"] == 2
    assert res.layer_counts["LLM"] == 0
    assert res.voucher_balance_ok is True
    assert res.voucher_line_count == 5  # 3 bacak (KS:7.96) + 2 bacak (KS yok)

    wb = load_workbook(res.luca_output_path)
    ws = wb[wb.sheetnames[0]]
    # İlk fiş (3 bacak, aynı Fiş No, Evrak No, MF)
    fis_nos = {ws.cell(row=r, column=1).value for r in (2, 3, 4)}
    evrak_nos = {ws.cell(row=r, column=5).value for r in (2, 3, 4)}
    belge_turleri = {ws.cell(row=r, column=11).value for r in (2, 3, 4)}
    assert len(fis_nos) == 1
    assert len(evrak_nos) == 1
    assert belge_turleri == {"MF"}

    assert ws.cell(row=2, column=4).value == "102.03.0001"
    assert ws.cell(row=2, column=8).value == 392.04
    assert ws.cell(row=3, column=4).value == "770.01.005"
    assert ws.cell(row=3, column=8).value == 7.96
    assert ws.cell(row=4, column=4).value == "108.01.001"
    assert ws.cell(row=4, column=9).value == 400.0

    # İkinci fiş (2 bacak, KS yok)
    assert ws.cell(row=5, column=4).value == "102.03.0001"
    assert ws.cell(row=5, column=8).value == 500.0
    assert ws.cell(row=6, column=4).value == "108.01.001"
    assert ws.cell(row=6, column=9).value == 500.0


def test_akbank_pdf_skipped_with_info_note(tmp_path: Path) -> None:
    pdf = tmp_path / "Akbank Hesap Ozeti.pdf"
    pdf.write_bytes(b"%PDF-1.4 synthetic")
    discovered = discover_directory(tmp_path, max_depth=1)
    assert not discovered.statements
    assert "Akbank PDF atlandı — komisyon (KS:) kırılımı için CSV kullanın" in discovered.notes


def test_llm_token_telemetry_and_overall_summary_table(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "gemma4:e4b"}]})
        if request.url.path == "/api/chat":
            return httpx.Response(
                200,
                json={
                    "prompt_eval_count": 120,
                    "eval_count": 30,
                    "message": {
                        "content": json.dumps(
                            {
                                "account_code": "770.09.001",
                                "confidence": 0.8,
                                "reason": "Sentetik LLM eşleşmesi",
                            }
                        )
                    },
                },
            )
        return httpx.Response(404)

    ws_paths = WorkspacePaths.from_root(tmp_path)
    ws_paths.ensure_dirs()
    chart = ChartOfAccounts(
        [
            AccountInfo(code="102.01.001", name="Örnek Banka", currency="TRY"),
            AccountInfo(code="770.02.005", name="Banka Masraf ve Komisyon", currency="TRY"),
            AccountInfo(code="770.09.001", name="Genel Giderler", currency="TRY"),
        ]
    )
    chart.save_cache(ws_paths.accounts_cache_path)

    stmt = tmp_path / "karma.csv"
    stmt.write_text(
        "\n".join(
            [
                "Tarih;Açıklama;Tutar",
                "10.12.2026;EFT BSMV Ücreti;-15,00",
                "11.12.2026;Belirsiz Ödeme X;-200,00",
            ]
        ),
        encoding="utf-8-sig",
    )

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        llm = OllamaClient(model="gemma4:e4b", client=http_client)
        res = run_statement_pipeline(
            statement_path=stmt,
            profile=load_profile("signed_amount", workspace=ws_paths),
            workspace=ws_paths,
            bank_account_code="102.01.001",
            llm_client=llm,
            dry_run=True,
        )

    assert res.llm_calls == 1
    assert res.llm_prompt_tokens == 120
    assert res.llm_completion_tokens == 30
    assert res.llm_total_tokens == 150
    assert res.elapsed_seconds >= 0.0
    assert res.voucher_balance_ok is True

    cli_mod._render_overall_summary([res], dry_run=True)
    out = capsys.readouterr().out
    assert "Genel Performans ve Dikkat Özeti" in out
    assert "TOPLAM" in out
    assert "150" in out
    assert "50.0%" in out
    assert "OK" in out
