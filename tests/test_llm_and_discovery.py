"""llm_client.py ve auto_discover.py birim testleri."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
from openpyxl import Workbook

from bank2luca.auto_discover import detect_statement_profile, discover_workspace_files
from bank2luca.llm_client import OllamaClient, build_chat_payload
from bank2luca.models import AccountInfo, StatementRow


def test_qwen3_payload_sets_think_false() -> None:
    qwen_payload = build_chat_payload("qwen3:8b", "test prompt")
    assert qwen_payload["think"] is False

    gemma_payload = build_chat_payload("gemma3:4b", "test prompt")
    assert "think" not in gemma_payload


def test_ollama_auto_discovery_and_suggestion() -> None:
    captured_payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})
        if request.url.path == "/api/chat":
            captured_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "message": {
                        "content": json.dumps(
                            {
                                "account_code": "770.05.001",
                                "confidence": 0.8,
                                "reason": "Yazılım abonelik gideri",
                            }
                        )
                    }
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        client = OllamaClient(client=http_client)
        row = StatementRow(
            row_index=1,
            txn_date=date(2026, 12, 12),
            description="Örnek Bulut Hizmet Bedeli",
            amount=Decimal("-750.00"),
            direction="out",
        )
        candidates = [
            AccountInfo(code="770.05.001", name="Yazılım ve Bulut Giderleri"),
            AccountInfo(code="320.01.001", name="Satıcılar"),
        ]
        decision = client.suggest_account(row, candidates)

    assert client.model == "qwen3:4b"
    assert captured_payloads[0]["think"] is False
    assert decision is not None
    assert decision.account_code == "770.05.001"
    assert decision.source == "llm"
    assert decision.review_required is True


def test_ollama_circuit_breaker_opens_on_failures() -> None:
    call_count = 0

    def failing_handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        return httpx.Response(500, text="server error")

    transport = httpx.MockTransport(failing_handler)
    with httpx.Client(transport=transport) as http_client:
        client = OllamaClient(client=http_client, failure_threshold=2)
        row = StatementRow(
            row_index=1,
            txn_date=date(2026, 12, 12),
            description="Test",
            amount=Decimal("-10.00"),
            direction="out",
        )
        candidates = [AccountInfo(code="770.01.001", name="Gider")]
        assert client.suggest_account(row, candidates) is None
        assert client.suggest_account(row, candidates) is None
        assert client.circuit_open is True
        count_before = call_count
        assert client.suggest_account(row, candidates) is None
        assert call_count == count_before


def test_auto_discover_classifies_files_and_profiles(tmp_path: Path) -> None:
    std_csv = tmp_path / "ekstre_split.csv"
    std_csv.write_text(
        "Tarih;Açıklama;Borç;Alacak\n01.12.2026;Test;100,00;0,00\n", encoding="utf-8"
    )

    signed_csv = tmp_path / "ekstre_signed.csv"
    signed_csv.write_text("Tarih;Açıklama;Tutar\n01.12.2026;Test;-100,00\n", encoding="utf-8")

    chart_xlsx = tmp_path / "hesap_plani.xlsx"
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.append(["Hesap Kodu", "Hesap Adı"])
    ws.append(["102.01.001", "Banka"])
    wb.save(chart_xlsx)

    xml_file = tmp_path / "edefter_2026.xml"
    xml_file.write_text("<xbrli:xbrl><gl-cor:entryHeader/></xbrli:xbrl>", encoding="utf-8")

    ignored = tmp_path / "20261201_sample_luca_fis.xlsx"
    wb.save(ignored)

    discovered = discover_workspace_files(tmp_path)
    assert len(discovered.statements) == 2
    assert chart_xlsx in discovered.charts
    assert xml_file in discovered.journals_xml
    assert detect_statement_profile(std_csv) == "standard"
    assert detect_statement_profile(signed_csv) == "signed_amount"
