"""llm_client.py ve auto_discover.py birim testleri."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import httpx
from openpyxl import Workbook

from bank2luca.auto_discover import detect_statement_profile, discover_workspace_files
from bank2luca.llm_client import (
    NO_MODEL_WARNING,
    OllamaClient,
    OllamaConfig,
    build_chat_payload,
    ensure_ollama_ready,
)
from bank2luca.models import AccountInfo, StatementRow


def test_qwen3_payload_sets_think_false() -> None:
    qwen_payload = build_chat_payload("qwen3:8b", "test prompt")
    assert qwen_payload["think"] is False

    gemma_payload = build_chat_payload("gemma4:e4b", "test prompt")
    assert gemma_payload["think"] is False


def test_ollama_prefers_gemma4_and_sets_think_false() -> None:
    captured: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [{"name": "llama3:8b"}, {"name": "qwen3:4b"}, {"name": "gemma4:e4b"}]
                },
            )
        if request.url.path == "/api/chat":
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "message": {
                        "content": json.dumps(
                            {
                                "account_code": "770.05.001",
                                "confidence": 0.8,
                                "reason": "Bulut hizmeti",
                            }
                        )
                    }
                },
            )
        return httpx.Response(404)

    with httpx.Client(transport=httpx.MockTransport(handler)) as http_client:
        client = OllamaClient(client=http_client)
        row = StatementRow(
            row_index=1,
            txn_date=date(2026, 12, 12),
            description="Örnek Bulut",
            amount=Decimal("-100.00"),
            direction="out",
        )
        decision = client.suggest_account(row, [AccountInfo(code="770.05.001", name="Bulut Gider")])

    assert client.model == "gemma4:e4b"
    assert captured[0]["think"] is False
    assert decision is not None and decision.account_code == "770.05.001"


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


def test_ensure_ollama_ready_autostarts_when_down(monkeypatch) -> None:
    import bank2luca.llm_client as llm_mod

    attempts = 0
    popen_calls: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={"models": [{"name": "qwen3:4b"}]})

    def fake_popen(cmd, **kwargs):
        popen_calls.append(list(cmd))
        return object()

    monkeypatch.setattr(llm_mod.shutil, "which", lambda name: "/usr/bin/ollama")
    monkeypatch.setattr(llm_mod.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(llm_mod.time, "sleep", lambda _s: None)

    transport = httpx.MockTransport(handler)
    with httpx.Client(transport=transport) as http_client:
        status = ensure_ollama_ready(
            OllamaConfig(base_url="http://127.0.0.1:11434"),
            auto_start=True,
            wait_seconds=1.0,
            http_client=http_client,
        )

    assert status.available is True
    assert status.model == "qwen3:4b"
    assert status.started_process is True
    assert status.warning == ""
    assert popen_calls == [["/usr/bin/ollama", "serve"]]


def test_ensure_ollama_ready_warns_when_no_models(monkeypatch) -> None:
    import bank2luca.llm_client as llm_mod

    popen_called = False

    def fail_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        raise AssertionError("subprocess.Popen çağrılmamalıydı")

    monkeypatch.setattr(llm_mod.subprocess, "Popen", fail_popen)
    transport = httpx.MockTransport(lambda _req: httpx.Response(200, json={"models": []}))
    with httpx.Client(transport=transport) as http_client:
        status = ensure_ollama_ready(
            OllamaConfig(base_url="http://127.0.0.1:11434"),
            auto_start=True,
            http_client=http_client,
        )

    assert status.available is False
    assert status.model is None
    assert status.started_process is False
    assert status.warning == NO_MODEL_WARNING
    assert "OLLAMA_MODELS" in status.warning
    assert "ollama list" in status.warning
    assert popen_called is False


def test_ensure_ollama_ready_no_autostart_and_remote_url(monkeypatch) -> None:
    import bank2luca.llm_client as llm_mod

    popen_called = False

    def fail_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        raise AssertionError("subprocess.Popen çağrılmamalıydı")

    def fail_connect(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(llm_mod.shutil, "which", lambda name: "/usr/bin/ollama")
    monkeypatch.setattr(llm_mod.subprocess, "Popen", fail_popen)

    transport = httpx.MockTransport(fail_connect)
    with httpx.Client(transport=transport) as http_client:
        status_disabled = ensure_ollama_ready(
            OllamaConfig(base_url="http://127.0.0.1:11434"),
            auto_start=False,
            http_client=http_client,
        )
        status_remote = ensure_ollama_ready(
            OllamaConfig(base_url="https://ollama.example.invalid", allow_remote=True),
            auto_start=True,
            http_client=http_client,
        )

    assert status_disabled.available is False
    assert status_disabled.started_process is False
    assert "ulaşılamadı" in status_disabled.warning
    assert status_remote.available is False
    assert status_remote.started_process is False
    assert "ulaşılamadı" in status_remote.warning
    assert popen_called is False


def test_cli_no_auto_start_ollama_flag_parsed_and_honored(tmp_path: Path, monkeypatch) -> None:
    import bank2luca.cli as cli_mod
    import bank2luca.llm_client as llm_mod

    parser = cli_mod.build_parser()
    auto_args = parser.parse_args(["--no-auto-start-ollama"])
    assert auto_args.no_auto_start_ollama is True
    run_args = parser.parse_args(["run", "ekstre.csv", "--no-auto-start-ollama"])
    assert run_args.no_auto_start_ollama is True

    monkeypatch.chdir(tmp_path)
    stmt = tmp_path / "banka.csv"
    stmt.write_text(
        "Tarih;Açıklama;Tutar\n12.12.2026;EFT BSMV Ücreti;-15,00\n",
        encoding="utf-8-sig",
    )

    popen_called = False

    def fail_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        raise AssertionError("subprocess.Popen çağrılmamalıydı")

    monkeypatch.setattr(llm_mod.shutil, "which", lambda name: "/usr/bin/ollama")
    monkeypatch.setattr(llm_mod.subprocess, "Popen", fail_popen)
    monkeypatch.setattr(
        llm_mod,
        "_probe_ollama_tags",
        lambda *_args, **_kwargs: (False, []),
    )

    exit_code = cli_mod.main(["--bank-account", "102.01.001", "--no-auto-start-ollama"])
    assert exit_code == 0
    assert popen_called is False


def test_ollama_client_sets_num_ctx_reuses_client_and_caches_success_only() -> None:
    import json
    from datetime import date
    from decimal import Decimal

    from bank2luca.llm_client import DEFAULT_OLLAMA_NUM_CTX, OllamaClient, build_chat_payload
    from bank2luca.models import AccountInfo, StatementRow

    payload = build_chat_payload("gemma4:e4b", "test")
    assert payload["think"] is False
    assert payload["options"]["num_ctx"] == DEFAULT_OLLAMA_NUM_CTX

    calls = 0
    seen_num_ctx: list[int] = []
    fail_first = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls, fail_first
        calls += 1
        body = json.loads(request.content.decode("utf-8"))
        seen_num_ctx.append(body["options"]["num_ctx"])
        if fail_first:
            fail_first = False
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(
            200,
            json={
                "message": {"content": json.dumps({"account_code": "320.01.001"})},
                "prompt_eval_count": 20,
                "eval_count": 5,
            },
        )

    row = StatementRow(
        row_index=1,
        txn_date=date(2026, 8, 10),
        description="ORNEK TEDARIKCI ODEMESI",
        amount=Decimal("-500.00"),
        direction="out",
    )
    candidates = [AccountInfo(code="320.01.001", name="ORNEK TEDARIKCI LTD.")]

    with httpx.Client(transport=httpx.MockTransport(handler)) as hc:
        client = OllamaClient(model="gemma4:e4b", client=hc, num_ctx=4096)
        assert client.suggest_account(row, candidates) is None
        first_ok = client.suggest_account(row, candidates)
        cached_ok = client.suggest_account(row, candidates)
        assert first_ok is not None and first_ok.account_code == "320.01.001"
        assert cached_ok == first_ok
        assert calls == 2
        assert client.llm_cache_hits == 1
        assert seen_num_ctx == [4096, 4096]

    owned = OllamaClient(model="gemma4:e4b")
    c1 = owned._get_client()
    c2 = owned._get_client()
    assert c1 is c2
    owned.close()
    assert owned._owned_client is None
