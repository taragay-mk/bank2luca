"""TCMB günlük XML döviz kuru istemcisi (yalnızca stdlib urllib + xml.etree)."""

from __future__ import annotations

import json
import logging
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from bank2luca import __version__
from bank2luca.safe_xml import parse_safe_xml
from bank2luca.workspace import atomic_write_text

logger = logging.getLogger(__name__)

DEFAULT_TCMB_TIMEOUT = 5.0
MAX_TCMB_RESPONSE_BYTES = 2 * 1024 * 1024  # 2 MiB
DEFAULT_MAX_REWIND_DAYS = 15
DEFAULT_FAILURE_THRESHOLD = 2
DEFAULT_DATE_MODE = "prev-business-day"
VALID_DATE_MODES = ("prev-business-day", "same-day")
EIGHT_DP = Decimal("0.00000001")
BREAKER_WARNING = (
    "TCMB kur servisine ulaşılamadı; kalan döviz satırları için kur sorgusu devre dışı bırakıldı."
)


@dataclass(frozen=True)
class TcmbRateResult:
    """TCMB bülteninden okunmuş tek bir döviz alış kuru sonucu."""

    currency: str
    rate: Decimal
    bulletin_date: date


def build_tcmb_url(target_date: date) -> str:
    """Belirtilen tarih için TCMB günlük XML bülten adresini üretir."""
    return f"https://www.tcmb.gov.tr/kurlar/{target_date:%Y%m}/{target_date:%d%m%Y}.xml"


def parse_tcmb_xml(xml_bytes: bytes) -> dict[str, Decimal]:
    """TCMB günlük XML içeriğindeki tüm `ForexBuying / Unit` kurlarını 8 ondalıkla ayrıştırır."""
    root = parse_safe_xml(xml_bytes)
    rates: dict[str, Decimal] = {}
    for currency_el in root.findall("Currency"):
        code = (currency_el.attrib.get("CurrencyCode") or "").strip().upper()
        if not code:
            continue
        fb_raw = (currency_el.findtext("ForexBuying") or "").strip().replace(",", ".")
        if not fb_raw:
            continue
        unit_raw = (currency_el.findtext("Unit") or "1").strip().replace(",", ".")
        try:
            unit = Decimal(unit_raw) if unit_raw else Decimal("1")
            forex_buying = Decimal(fb_raw)
        except InvalidOperation:
            continue
        if unit <= 0 or forex_buying <= 0:
            continue
        rates[code] = (forex_buying / unit).quantize(EIGHT_DP, rounding=ROUND_HALF_UP)
    return rates


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Yalnızca `https://` yönlendirmelerine izin veren handler."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not str(newurl).lower().startswith("https://"):
            raise ValueError(f"TCMB yönlendirmesi https:// dışında engellendi: {newurl!r}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_tcmb_fetch(
    url: str,
    timeout: float = DEFAULT_TCMB_TIMEOUT,
    *,
    max_bytes: int = MAX_TCMB_RESPONSE_BYTES,
) -> bytes:
    """`urllib.request` ile yalnızca `https://` ve boyut sınırlı TCMB XML indirir."""
    if not url.lower().startswith("https://"):
        raise ValueError(f"TCMB URL'si https:// ile başlamalıdır: {url!r}")
    req = urllib.request.Request(url, headers={"User-Agent": f"bank2luca/{__version__}"})
    opener = urllib.request.build_opener(_HttpsOnlyRedirectHandler())
    with opener.open(req, timeout=timeout) as response:
        data = response.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"TCMB yanıtı boyut sınırını aşıyor (> {max_bytes} bayt)")
    return data


class TcmbRateClient:
    """Bellek + disk önbellekli ve devre kesicili TCMB XML döviz alış kuru istemcisi."""

    def __init__(
        self,
        *,
        cache_path: Path | None = None,
        date_mode: str = DEFAULT_DATE_MODE,
        timeout: float = DEFAULT_TCMB_TIMEOUT,
        max_rewind_days: int = DEFAULT_MAX_REWIND_DAYS,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        dry_run: bool = False,
        fetcher: Callable[[str, float], bytes] | None = None,
    ) -> None:
        if date_mode not in VALID_DATE_MODES:
            choices = ", ".join(VALID_DATE_MODES)
            raise ValueError(f"Geçersiz TCMB tarih kuralı: {date_mode!r}. Seçenekler: {choices}")
        self.cache_path = cache_path
        self.date_mode = date_mode
        self.timeout = timeout
        self.max_rewind_days = max(0, max_rewind_days)
        self.failure_threshold = max(1, failure_threshold)
        self.dry_run = dry_run
        self._fetcher = fetcher or default_tcmb_fetch
        self._bulletins: dict[str, dict[str, Decimal]] = {}
        self._date_map: dict[str, str] = {}
        self._consecutive_failures = 0
        self.circuit_open = False
        self.warning = ""
        self._load_cache()

    def _load_cache(self) -> None:
        if self.cache_path is None or not self.cache_path.is_file():
            return
        try:
            raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("TCMB önbellek dosyası okunamadı (%s): %s", self.cache_path, exc)
            return
        if not isinstance(raw, dict):
            return
        for iso_date, rates_dict in raw.get("bulletins", {}).items():
            if not isinstance(rates_dict, dict):
                continue
            parsed: dict[str, Decimal] = {}
            for code, val in rates_dict.items():
                try:
                    parsed[str(code).upper()] = Decimal(str(val))
                except InvalidOperation:
                    continue
            if parsed:
                self._bulletins[str(iso_date)] = parsed
        raw_map = raw.get("date_map", {})
        if isinstance(raw_map, dict):
            self._date_map = {str(k): str(v) for k, v in raw_map.items()}

    def _save_cache(self) -> None:
        if self.dry_run or self.cache_path is None:
            return
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        payload: dict[str, Any] = {
            "version": 1,
            "bulletins": {
                iso_date: {code: str(rate) for code, rate in rates.items()}
                for iso_date, rates in sorted(self._bulletins.items())
            },
            "date_map": dict(sorted(self._date_map.items())),
        }
        atomic_write_text(
            self.cache_path,
            json.dumps(payload, ensure_ascii=False, indent=2),
        )

    def _record_failure(self) -> None:
        self._consecutive_failures += 1
        if self._consecutive_failures >= self.failure_threshold:
            self.circuit_open = True
            self.warning = BREAKER_WARNING

    def _fetch_bulletin(self, start_date: date) -> tuple[date, dict[str, Decimal]] | None:
        for delta in range(self.max_rewind_days + 1):
            candidate = start_date - timedelta(days=delta)
            if candidate.weekday() >= 5:
                continue
            iso_key = candidate.isoformat()
            if iso_key in self._bulletins:
                self._consecutive_failures = 0
                return candidate, self._bulletins[iso_key]
            url = build_tcmb_url(candidate)
            result = self._try_fetch_candidate(candidate, url)
            if result == "not_found":
                continue
            if result is None:
                return None
            self._bulletins[iso_key] = result
            self._consecutive_failures = 0
            return candidate, result
        if not self.circuit_open:
            logger.warning(
                "TCMB bülteni bulunamadı: başlangıç=%s, geri bakma=%d gün",
                start_date.isoformat(),
                self.max_rewind_days,
            )
        return None

    def _try_fetch_candidate(self, candidate: date, url: str) -> dict[str, Decimal] | str | None:
        try:
            xml_bytes = self._fetcher(url, self.timeout)
            rates = parse_tcmb_xml(xml_bytes)
            if not rates:
                self._record_failure()
                return None
            return rates
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return "not_found"
            self._record_failure()
            return None
        except (urllib.error.URLError, TimeoutError, OSError, ET.ParseError):
            self._record_failure()
            return None

    def get_rate(self, txn_date: date, currency: str) -> TcmbRateResult | None:
        """İşlem tarihi ve döviz kodu için TCMB Döviz Alış kurunu döndürür."""
        code = (currency or "TRY").upper().strip()
        if not code or code == "TRY":
            return None

        map_key = f"{self.date_mode}:{txn_date.isoformat()}"
        cached_iso = self._date_map.get(map_key)
        if cached_iso and cached_iso in self._bulletins:
            rate = self._bulletins[cached_iso].get(code)
            if rate is None:
                return None
            return TcmbRateResult(
                currency=code,
                rate=rate,
                bulletin_date=date.fromisoformat(cached_iso),
            )

        if self.circuit_open:
            return None

        start_date = (
            txn_date - timedelta(days=1) if self.date_mode == "prev-business-day" else txn_date
        )
        fetched = self._fetch_bulletin(start_date)
        if fetched is None:
            return None

        bulletin_date, rates = fetched
        self._date_map[map_key] = bulletin_date.isoformat()
        self._save_cache()

        rate = rates.get(code)
        if rate is None:
            return None
        return TcmbRateResult(currency=code, rate=rate, bulletin_date=bulletin_date)
