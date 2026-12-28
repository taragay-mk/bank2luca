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

from bank2luca.bank_registry import lookup_bank_by_code
from bank2luca.chart import is_closed_account
from bank2luca.models import AccountInfo, MatchDecision, StatementRow
from bank2luca.normalization import mask_llm_pii
from bank2luca.sanitizer import sanitize_description

_PROMPT_BANK_CODES = ("0067", "0064", "0062", "0015", "0010", "0012", "0046", "0111", "0134")
_PROMPT_BANK_EXAMPLES = ", ".join(
    info.name for code in _PROMPT_BANK_CODES if (info := lookup_bank_by_code(code)) is not None
)

DEFAULT_SYSTEM_PROMPT = (
    "Türk muhasebe standartlarına (TDHP) göre banka hareketine uygun tek bir karşı hesap kodu seç. "
    "KURALLAR:\n"
    f"1. Açıklamadaki banka adları ({_PROMPT_BANK_EXAMPLES} vb.) transferin yapıldığı/döndüğü "
    "bankayı belirtir; kredi borcu (300/400) anlamına gelmez!\n"
    "2. '... giden işlemin iadesi / <BANKA>' satırları kredi değil, gönderilen kişi/cari "
    "(335.* veya ilgili cari) iadesidir.\n"
    "3. 'ÜCRETİ', 'BSMV', 'TAAHHÜDE UYMAMA ÜCRETİ' banka masrafıdır, personel brüt ücret "
    "gideri değildir; maaş ödemeleri 770 değil 335.* hesabına gider.\n"
    "4. Yön uyumu (GİRİŞ -> gelir/alacak/iade, ÇIKIŞ -> gider/borç/ödeme) ve döviz uyumu "
    "(dövizli hesapta TRY cari seçme) zorunludur.\n"
    "5. 'DÖVİZ ALIŞ/SATIŞ', 'EFEKTİF', 'KAMBİYO', 'ARBİTRAJ' işlemleri bankalar arası 102.* "
    "transferidir; asla 600.* mal satışı, 120.*/320.* cari veya stopaj değildir.\n"
    "6. EFT/havale/FAST/banka/mektup masrafları asla 180.*, 120.*, 320.*, 600.* veya personel "
    "770.* değildir; 'TERS İŞLEM' / 'İPTAL' satırları asla 649.* gelir hesabı değildir.\n"
    "7. Başka bir bankanın adını taşıyan hesap kodunu (ör. QNB/VakıfBank ekstresinde Akbank "
    "hesabı) asla önerme.\n"
    "8. Birebir kişi ad-soyadı veya firma unvanı eşleşmiyorsa tahmini cari seçme; "
    "yalnızca ilk ad veya sadece soyad tutması yetmez, account_code değerini null döndür.\n"
    "9. Sigorta poliçe iptal/iadesi hasar tazminatı (679.*) değildir; ilgili sigorta acentesi "
    "carisine eşlenmelidir.\n"
    "Yalnızca geçerli JSON nesnesi döndür."
)

DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_OLLAMA_NUM_CTX = 4096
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
    num_ctx: int = DEFAULT_OLLAMA_NUM_CTX
    allow_remote: bool = False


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


def validate_ollama_url(base_url: str, *, allow_remote: bool = False) -> str:
    """Ollama URL'sini doğrular; uzak adresler için HTTPS ve açık izin zorunludur."""
    cleaned = base_url.strip().rstrip("/")
    parsed = urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").lower()
    if scheme not in ("http", "https") or not host:
        raise ValueError(f"Geçersiz Ollama adresi: {base_url!r}")
    if host in LOCAL_HOSTS:
        return cleaned
    if scheme != "https":
        raise ValueError(
            f"Uzak Ollama adresi için https:// zorunludur (http:// reddedildi): {base_url!r}"
        )
    if not allow_remote:
        raise ValueError(
            "Uzak Ollama adresine veri göndermek için --allow-remote-llm bayrağı zorunludur: "
            f"{base_url!r}"
        )
    return cleaned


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
    ollama_bin = shutil.which("ollama")
    if ollama_bin is None:
        return False
    try:
        subprocess.Popen(
            [ollama_bin, "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except OSError:
        return False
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
    validated_url = validate_ollama_url(config.base_url, allow_remote=config.allow_remote)
    reachable, models = _probe_ollama_tags(
        validated_url,
        config.probe_timeout,
        client=http_client,
    )
    started_process = False

    if (
        not reachable
        and auto_start
        and _is_local_ollama_url(validated_url)
        and _start_ollama_serve()
    ):
        started_process = True
        reachable, models = _wait_for_ollama(
            validated_url,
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


def select_preferred_model(available_models: Sequence[str]) -> str | None:
    """`/api/tags` yanıtından öncelik sırasına göre en uygun yerel modeli seçer."""
    if not available_models:
        return None
    preferences = ("gemma4", "qwen2.5", "qwen3", "phi4-mini", "llama3")
    for prefix in preferences:
        for name in available_models:
            if prefix in name.lower():
                return name
    return available_models[0]


select_best_model = select_preferred_model


def build_system_prompt(own_company_name: str = "") -> str:
    """Aktif şirket unvanını içeren genel TDHP sistem promptunu oluşturur."""
    company_rule = ""
    if own_company_name.strip():
        company_rule = (
            f"0. Bizim şirketimiz '{own_company_name.strip()}'dir. Açıklamadaki gönderici/alıcı "
            "bizim şirketimizse bu işlem şirket içi virmandır (102.*), asla başka bir 120.*/320.* "
            "cariye eşlenemez. Doğrudan eşleşme yoksa benzer sektör/kelimeyle (ör. Lojistik, "
            "Ticaret) asla rastgele cari uydurma; account_code değerini null döndür.\n"
        )
    return f"{company_rule}{DEFAULT_SYSTEM_PROMPT}"


def build_chat_payload(
    model: str,
    prompt: str,
    system_prompt: str = DEFAULT_SYSTEM_PROMPT,
    *,
    num_ctx: int = DEFAULT_OLLAMA_NUM_CTX,
) -> dict[str, Any]:
    """Ollama `/api/chat` gövdesini oluşturur (`think: false`, JSON, `num_ctx`, `temp=0`)."""
    return {
        "model": model,
        "stream": False,
        "think": False,
        "format": "json",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ],
        "options": {"temperature": 0.0, "num_ctx": num_ctx},
    }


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
        own_company_name: str = "",
        num_ctx: int = DEFAULT_OLLAMA_NUM_CTX,
        allow_remote: bool = False,
    ) -> None:
        self.base_url = validate_ollama_url(base_url, allow_remote=allow_remote)
        self.allow_remote = allow_remote
        self.model = model
        self.timeout = timeout
        self.failure_threshold = max(1, failure_threshold)
        self._client = client
        self._owned_client: httpx.Client | None = None
        self.own_company_name = own_company_name
        self.num_ctx = max(512, num_ctx)
        self._consecutive_failures = 0
        self._circuit_open = False
        self._decision_cache: dict[tuple[Any, ...], MatchDecision | None] = {}
        self.warning = ""
        self.llm_calls = 0
        self.llm_cache_hits = 0
        self.llm_prompt_tokens = 0
        self.llm_completion_tokens = 0

    def __enter__(self) -> OllamaClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        """İstemcinin açtığı kalıcı HTTP bağlantısını kapatır."""
        if self._owned_client is not None:
            self._owned_client.close()
            self._owned_client = None

    @property
    def llm_total_tokens(self) -> int:
        """Toplam lokal token (prompt + completion)."""
        return self.llm_prompt_tokens + self.llm_completion_tokens

    def reset_stats(self) -> None:
        """Dosya bazlı LLM çağrı ve token sayaçlarını sıfırlar."""
        self.llm_calls = 0
        self.llm_cache_hits = 0
        self.llm_prompt_tokens = 0
        self.llm_completion_tokens = 0

    def reset_cache(self) -> None:
        """Çalışma içi açıklama önbelleğini temizler."""
        self._decision_cache.clear()

    @property
    def circuit_open(self) -> bool:
        """Circuit-breaker açık mı (fallback moduna geçildi mi)?"""
        return self._circuit_open

    def _get_client(self) -> httpx.Client:
        if self._client is not None:
            return self._client
        if self._owned_client is None:
            self._owned_client = httpx.Client(timeout=self.timeout)
        return self._owned_client

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._circuit_open = False

    def _record_failure(self, detail: str = "") -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self._circuit_open = True
            suffix = f" ({detail})" if detail else ""
            self.warning = (
                f"Ollama devre kesici açıldı{suffix}; kalan satırlar deterministik işlenecek."
            )

    def reset_circuit(self) -> None:
        """Circuit-breaker durumunu sıfırlar."""
        self._consecutive_failures = 0
        self._circuit_open = False
        self.warning = ""

    def discover_model(self) -> str | None:
        """Ollama `/api/tags` uç noktasından yüklü modelleri keşfeder."""
        if self.model:
            return self.model
        if self._circuit_open:
            return None
        url = f"{self.base_url}/api/tags"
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
            else:
                self.warning = NO_MODEL_WARNING
            return chosen
        except httpx.TimeoutException:
            self._record_failure("zaman aşımı")
            return None
        except (httpx.HTTPError, ValueError, KeyError):
            self._record_failure("bağlantı hatası")
            return None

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

        cand_codes = {acc.code.strip() for acc in candidates}
        leaf_candidates = [
            acc
            for acc in candidates
            if not is_closed_account(acc.name)
            and not any(
                other != acc.code
                and other.startswith((f"{acc.code}.", f"{acc.code}-", f"{acc.code}/"))
                for other in cand_codes
            )
        ]
        visible_candidates = leaf_candidates[:15]
        allowed_codes = {acc.code: acc.name for acc in visible_candidates}
        if not allowed_codes:
            return None
        desc_key = " ".join((row.sanitized_description or row.description).casefold().split())
        cache_key = (
            model,
            row.direction,
            (row.currency or "TRY").upper(),
            desc_key,
            tuple(sorted(allowed_codes)),
        )
        if cache_key in self._decision_cache:
            self.llm_cache_hits += 1
            return self._decision_cache[cache_key]

        prompt = _build_suggestion_prompt(row, visible_candidates)
        payload = build_chat_payload(
            model=model,
            prompt=prompt,
            system_prompt=build_system_prompt(self.own_company_name),
            num_ctx=self.num_ctx,
        )

        client = self._get_client()
        try:
            response = client.post(f"{self.base_url}/api/chat", json=payload)
            response.raise_for_status()
            data = response.json()
            self.llm_calls += 1
            self.llm_prompt_tokens += int(data.get("prompt_eval_count") or 0)
            self.llm_completion_tokens += int(data.get("eval_count") or 0)
            content = str(data.get("message", {}).get("content", ""))
            parsed = parse_llm_json_response(content)
            self._record_success()
        except httpx.TimeoutException:
            self._record_failure("zaman aşımı")
            return None
        except (httpx.HTTPError, ValueError, KeyError):
            self._record_failure("bağlantı hatası")
            return None

        decision = _decision_from_payload(parsed, allowed_codes, model)
        self._decision_cache[cache_key] = decision
        return decision


def _llm_safe_description(row: StatementRow) -> str:
    if row.sanitized_description:
        return mask_llm_pii(row.sanitized_description)
    masked_raw = mask_llm_pii(row.description)
    staged = masked_raw.replace("[EMAIL]", "LLMEMAILMASK").replace("[TEL]", "LLMTELMASK")
    cleaned = sanitize_description(staged, strip_iban=True)
    return cleaned.replace("LLMEMAILMASK", "[EMAIL]").replace("LLMTELMASK", "[TEL]")


def _build_suggestion_prompt(row: StatementRow, candidates: Sequence[AccountInfo]) -> str:
    candidate_lines = "\n".join(f"- {acc.code}: {acc.name}" for acc in candidates[:15])
    direction_tr = "GİRİŞ (hesaba para geldi)" if row.direction == "in" else "ÇIKIŞ (para çıktı)"
    safe_desc = _llm_safe_description(row)
    return (
        "Aşağıdaki banka hareketi için sadece listeden tek bir uygun karşı hesap kodu seç.\n"
        f"Tarih: {row.txn_date.strftime('%d.%m.%Y')}\n"
        f"Yön: {direction_tr}\n"
        f"Tutar: {row.abs_amount} {row.currency}\n"
        f"Açıklama: {safe_desc}\n\n"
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
    raw_code = parsed.get("account_code")
    if raw_code is None:
        return None
    code = str(raw_code).strip()
    if not code or code not in allowed_codes:
        return None
    if is_closed_account(allowed_codes[code]):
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
