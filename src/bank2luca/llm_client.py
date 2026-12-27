"""Ollama tabanlı isteğe bağlı hesap öneri istemcisi (circuit-breaker korumalı)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from bank2luca.models import AccountInfo, MatchDecision, StatementRow

DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
JSON_BLOCK_RE = re.compile(r"\{.*\}", re.DOTALL)
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
OLLAMA_POLL_INTERVAL = 0.3
UNREACHABLE_WARNING = "Ollama servisine ulaşılamadı; deterministik modda devam ediliyor."
NO_MODEL_WARNING = (
    "Ollama ayakta ancak kurulu sohbet modeli bulunamadı "
    "(ollama list / OLLAMA_MODELS kontrol edin); deterministik modda devam ediliyor."
)


@dataclass(frozen=True)
class OllamaConfig:
    """Ollama bağlantı ve model keşif ayarları."""

    base_url: str = DEFAULT_OLLAMA_BASE_URL
    model: str | None = None
    timeout: float = 20.0
    probe_timeout: float = 1.5


@dataclass(frozen=True)
class OllamaStatus:
    """Ollama ön kontrol (preflight) sonucu."""

    available: bool
    model: str | None = None
    started_process: bool = False
    warning: str = ""


def _is_local_ollama_url(base_url: str) -> bool:
    parsed = urlparse(base_url)
    host = (parsed.hostname or "").lower()
    return host in LOCAL_HOSTS


def _extract_model_names(payload: Any) -> list[str]:
    if not isinstance(payload, dict):
        return []
    raw_models = payload.get("models", [])
    if not isinstance(raw_models, list):
        return []
    return [
        str(item["name"]).strip()
        for item in raw_models
        if isinstance(item, dict) and item.get("name")
    ]


def _probe_ollama_tags(
    base_url: str,
    timeout: float,
    client: httpx.Client | None = None,
) -> tuple[bool, list[str]]:
    url = f"{base_url.rstrip('/')}/api/tags"
    owns_client = client is None
    http_client = client if client is not None else httpx.Client(timeout=timeout)
    try:
        response = http_client.get(url)
        response.raise_for_status()
        return True, _extract_model_names(response.json())
    except (httpx.HTTPError, ValueError):
        return False, []
    finally:
        if owns_client:
            http_client.close()


def _start_ollama_serve() -> bool:
    if shutil.which("ollama") is None:
        return False
    subprocess.Popen(
        ["ollama", "serve"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return True


def _wait_for_ollama(
    base_url: str,
    timeout: float,
    wait_seconds: float,
    client: httpx.Client | None = None,
) -> tuple[bool, list[str]]:
    deadline = time.monotonic() + max(0.0, wait_seconds)
    while True:
        time.sleep(OLLAMA_POLL_INTERVAL)
        reachable, models = _probe_ollama_tags(base_url, timeout, client=client)
        if reachable or time.monotonic() >= deadline:
            return reachable, models


def ensure_ollama_ready(
    config: OllamaConfig,
    *,
    auto_start: bool = True,
    wait_seconds: float = 3.0,
    http_client: httpx.Client | None = None,
) -> OllamaStatus:
    """Ollama `/api/tags` ön kontrolünü yapar; gerekirse yerel servisi başlatır."""
    reachable, models = _probe_ollama_tags(
        config.base_url,
        config.probe_timeout,
        client=http_client,
    )
    started_process = False

    if (
        not reachable
        and auto_start
        and _is_local_ollama_url(config.base_url)
        and _start_ollama_serve()
    ):
        started_process = True
        reachable, models = _wait_for_ollama(
            config.base_url,
            config.probe_timeout,
            wait_seconds,
            client=http_client,
        )

    if not reachable:
        return OllamaStatus(
            available=False,
            model=None,
            started_process=started_process,
            warning=UNREACHABLE_WARNING,
        )

    selected = config.model or select_best_model(models)
    if not selected:
        return OllamaStatus(
            available=False,
            model=None,
            started_process=started_process,
            warning=NO_MODEL_WARNING,
        )

    return OllamaStatus(
        available=True,
        model=selected,
        started_process=started_process,
        warning="",
    )


def is_qwen3_model(model_name: str) -> bool:
    """Model adının `qwen3` ailesine ait olup olmadığını kontrol eder."""
    return "qwen3" in model_name.lower()


def select_preferred_model(available_models: Sequence[str]) -> str | None:
    """`/api/tags` yanıtından en uygun yerel modeli seçer."""
    if not available_models:
        return None
    preferences = ("qwen3", "gemma", "llama3", "mistral", "qwen2")
    for prefix in preferences:
        for name in available_models:
            if prefix in name.lower():
                return name
    return available_models[0]


select_best_model = select_preferred_model


def build_chat_payload(
    model: str,
    prompt: str,
    system_prompt: str = "Yalnızca geçerli JSON nesnesi döndür.",
) -> dict[str, Any]:
    """Ollama `/api/chat` istek gövdesini oluşturur; `qwen3` için `think: false` ekler."""
    payload: dict[str, Any] = {
        "model": model,
        "stream": False,
        "format": "json",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "options": {"temperature": 0.0},
    }
    if is_qwen3_model(model):
        payload["think"] = False
    return payload


def parse_llm_json_response(raw_text: str) -> dict[str, Any] | None:
    """Model çıktısından JSON nesnesini güvenli şekilde ayrıştırır."""
    cleaned = raw_text.strip()
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        match = JSON_BLOCK_RE.search(cleaned)
        if not match:
            return None
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else None
        except json.JSONDecodeError:
            return None


class OllamaClient:
    """`/api/tags` otomatik model keşfi ve circuit-breaker fallback destekli Ollama istemcisi."""

    def __init__(
        self,
        base_url: str = DEFAULT_OLLAMA_BASE_URL,
        model: str | None = None,
        timeout: float = 20.0,
        failure_threshold: int = 2,
        client: httpx.Client | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.failure_threshold = max(1, failure_threshold)
        self._client = client
        self._consecutive_failures = 0
        self._circuit_open = False

    @property
    def circuit_open(self) -> bool:
        """Circuit-breaker açık mı (fallback moduna geçildi mi)?"""
        return self._circuit_open

    def _get_client(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        return httpx.Client(timeout=self.timeout)

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._circuit_open = False

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self._circuit_open = True

    def reset_circuit(self) -> None:
        """Circuit-breaker durumunu sıfırlar."""
        self._consecutive_failures = 0
        self._circuit_open = False

    def discover_model(self) -> str | None:
        """Ollama `/api/tags` uç noktasından yüklü modelleri keşfeder."""
        if self.model:
            return self.model
        if self._circuit_open:
            return None
        url = f"{self.base_url}/api/tags"
        owns_client = self._client is None
        client = self._get_client()
        try:
            response = client.get(url)
            response.raise_for_status()
            data = response.json()
            models = [
                str(item["name"]).strip()
                for item in data.get("models", [])
                if isinstance(item, dict) and item.get("name")
            ]
            chosen = select_preferred_model(models)
            if chosen:
                self.model = chosen
                self._record_success()
            return chosen
        except (httpx.HTTPError, ValueError, KeyError):
            self._record_failure()
            return None
        finally:
            if owns_client:
                client.close()

    def suggest_account(
        self,
        row: StatementRow,
        candidates: Sequence[AccountInfo],
    ) -> MatchDecision | None:
        """Aday hesaplar arasından tek bir hareket için en uygun karşı hesabı önerir."""
        if self._circuit_open or not candidates:
            return None
        model = self.discover_model()
        if not model:
            return None

        allowed_codes = {acc.code: acc.name for acc in candidates}
        prompt = _build_suggestion_prompt(row, candidates)
        payload = build_chat_payload(model=model, prompt=prompt)

        owns_client = self._client is None
        client = self._get_client()
        try:
            response = client.post(f"{self.base_url}/api/chat", json=payload)
            response.raise_for_status()
            data = response.json()
            content = str(data.get("message", {}).get("content", ""))
            parsed = parse_llm_json_response(content)
            self._record_success()
        except (httpx.HTTPError, ValueError, KeyError):
            self._record_failure()
            return None
        finally:
            if owns_client:
                client.close()

        return _decision_from_payload(parsed, allowed_codes, model)


def _build_suggestion_prompt(row: StatementRow, candidates: Sequence[AccountInfo]) -> str:
    candidate_lines = "\n".join(f"- {acc.code}: {acc.name}" for acc in candidates[:15])
    direction_tr = "GİRİŞ (hesaba para geldi)" if row.direction == "in" else "ÇIKIŞ (para çıktı)"
    return (
        "Aşağıdaki banka hareketi için sadece listeden tek bir uygun karşı hesap kodu seç.\n"
        f"Tarih: {row.txn_date.strftime('%d.%m.%Y')}\n"
        f"Yön: {direction_tr}\n"
        f"Tutar: {row.abs_amount} {row.currency}\n"
        f"Açıklama: {row.sanitized_description or row.description}\n\n"
        f"Aday hesaplar:\n{candidate_lines}\n\n"
        'Yanıt JSON şeması: {"account_code": "...", "confidence": 0.0-1.0, "reason": "..."}'
    )


def _decision_from_payload(
    parsed: dict[str, Any] | None,
    allowed_codes: dict[str, str],
    model: str,
) -> MatchDecision | None:
    if not parsed:
        return None
    code = str(parsed.get("account_code", "")).strip()
    if code not in allowed_codes:
        return None
    try:
        raw_conf = float(parsed.get("confidence", 0.5))
    except (TypeError, ValueError):
        raw_conf = 0.5
    confidence = round(max(0.0, min(0.85, raw_conf)), 2)
    reason = str(parsed.get("reason", "")).strip() or f"Ollama ({model}) önerisi"
    return MatchDecision(
        account_code=code,
        account_name=allowed_codes[code],
        source="llm",
        confidence=confidence,
        reason=reason,
        review_required=True,
    )
