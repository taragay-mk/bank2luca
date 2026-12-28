"""Koordinat tabanlı, OCR gerektirmeyen dijital banka ekstresi PDF okuyucu (`pdfplumber`)."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pdfplumber
from pdfplumber.utils.exceptions import MalformedPDFException, PdfminerException

from bank2luca.models import StatementRow
from bank2luca.normalization import SPLIT_IBAN_RE, normalize_iban
from bank2luca.sanitizer import build_clean_description, extract_exchange_rate
from bank2luca.tabular import (
    DOT4_AMOUNT_RE,
    PDF_DATE_TOKEN_RE,
    fold_turkish,
    parse_date,
    parse_turkish_decimal,
)

PDF_READ_ERRORS = (OSError, ValueError, RuntimeError, PdfminerException, MalformedPDFException)
SCANNED_PDF_WARNING = (
    "Metin tabanlı olmayan (taranmış) PDF atlandı — dijital PDF veya XLSX/CSV kullanın"
)
MIN_DIGITAL_TEXT_CHARS = 40
BALANCE_TOLERANCE = Decimal("0.01")
_WHITESPACE_RE = re.compile(r"\s+")
_CURRENCY_SUFFIX_RE = re.compile(r"\s*(?:TL|TRY|USD|EUR|GBP|CHF)\b", re.IGNORECASE)
_CURRENCY_NORM_MAP = {
    "TL": "TRY",
    "TRY": "TRY",
    "₺": "TRY",
    "USD": "USD",
    "$": "USD",
    "EUR": "EUR",
    "€": "EUR",
    "GBP": "GBP",
    "£": "GBP",
    "CHF": "CHF",
}
_HEADER_CURRENCY_LABEL_RE = re.compile(
    r"(?:para\s*birimi|d[öo]viz\s*cinsi|hesap\s*d[öo]viz(?:\s*cinsi)?|"
    r"hesap\s*t[üu]r[üu]|currency)\s*[:=\-]?\s*(TL|TRY|USD|EUR|GBP|CHF|₺|€|\$|£)",
    re.IGNORECASE,
)
_AMOUNT_CURRENCY_RE = re.compile(
    r"[+-]?\d[\d.,]*\s*(?:(TL|TRY|USD|EUR|GBP|CHF)\b|(₺|€|\$|£))|(₺|€|\$|£)\s*[+-]?\d[\d.,]*",
    re.IGNORECASE,
)
_FX_MENTION_RE = re.compile(r"\b(?:USD|EUR|GBP|CHF)\b|[€$£]", re.IGNORECASE)
_PDF_FX_UNRESOLVED_WARNING = (
    "PDF'de döviz kodu/sembolü algılandı ancak para birimi kesinleştirilemedi — "
    "satırları kontrol edin."
)

DATE_TOKEN_RE = PDF_DATE_TOKEN_RE
AMOUNT_TOKEN_RE = re.compile(r"^[+-]?(?:\d{1,3}(?:\.\d{3})+,\d{1,4}|\d+,\d{1,4}|\d+\.\d{2,4}|\d+)$")
ACCOUNT_NO_RE = re.compile(
    r"hesap\s*(?:no|numaras[ıi])\s*[:=]?\s*([\d\-/*]{4,24})",
    re.IGNORECASE,
)
OWN_COMPANY_RE = re.compile(r"(?:say[ıi]n|unvan)\s*[:=]?\s*([^\r\n]+)", re.IGNORECASE)
TOTAL_WITHDRAW_RE = re.compile(
    r"toplam\s*[çc]ekilen\s*[:=]?\s*([+-]?\d[\d.,]*)",
    re.IGNORECASE,
)
TOTAL_DEPOSIT_RE = re.compile(
    r"toplam\s*yat[ıi]r[ıi]lan\s*[:=]?\s*([+-]?\d[\d.,]*)",
    re.IGNORECASE,
)
OPENING_BAL_RE = re.compile(
    r"d[öo]nem\s*ba[şs][ıi](?:\s*devreden)?\s*bakiye(?:si)?\s*[:=]?\s*([+-]?\d[\d.,]*)",
    re.IGNORECASE,
)
SKIP_LINE_MARKERS = (
    "devir bakiyesi",
    "devreden bakiye",
    "genel toplam",
    "sayfa toplam",
    "mersis",
    "ticaret sicil",
    "genel mudurluk",
    "www.",
    "tum haklari",
    "sayfa ",
)


class PdfBalanceValidationError(ValueError):
    """PDF yürüyen bakiye zinciri kırıldığında fırlatılır."""


@dataclass(frozen=True)
class PdfReadResult:
    """Dijital PDF okuma ve yürüyen bakiye doğrulama sonucu."""

    rows: list[StatementRow]
    header_text: str = ""
    own_company: str = ""
    iban: str = ""
    account_number: str = ""
    opening_balance: Decimal | None = None
    total_withdrawals: Decimal | None = None
    total_deposits: Decimal | None = None
    warnings: tuple[str, ...] = ()
    is_scanned: bool = False


@dataclass(frozen=True)
class _AnchorRow:
    page_idx: int
    y_center: float
    txn_date: date
    amount: Decimal
    balance: Decimal | None
    desc_parts: list[str]
    raw_words: list[dict[str, Any]]


def read_pdf_first_page_text(path: Path) -> str:
    """PDF'nin ilk sayfasındaki metin katmanını güvenli biçimde okur; okunamazsa `""` döndürür."""
    try:
        with pdfplumber.open(path) as pdf:
            return pdf.pages[0].extract_text() or "" if pdf.pages else ""
    except PDF_READ_ERRORS:
        return ""


def is_text_based_pdf(path: Path, *, min_chars: int = MIN_DIGITAL_TEXT_CHARS) -> bool:
    """PDF içinde OCR gerektirmeyen dijital metin katmanı olup olmadığını kontrol eder."""
    try:
        with pdfplumber.open(path) as pdf:
            total = 0
            for page in pdf.pages:
                text = page.extract_text() or ""
                total += len(_WHITESPACE_RE.sub("", text))
                if total >= min_chars:
                    return True
            return False
    except PDF_READ_ERRORS:
        return False


def parse_pdf_amount(raw: str) -> Decimal | None:
    """Türkçe (`-679.597,28 TL`) ve noktalı 4 ondalıklı (`-43562.5000`) tutarları ayrıştırır."""
    if not raw:
        return None
    cleaned = raw.replace("\xa0", " ").strip()
    cleaned = _CURRENCY_SUFFIX_RE.sub("", cleaned).strip()
    if DOT4_AMOUNT_RE.match(cleaned):
        return Decimal(cleaned)
    return parse_turkish_decimal(cleaned)


def _normalize_currency_token(raw: str) -> str | None:
    key = raw.strip().upper()
    return _CURRENCY_NORM_MAP.get(key)


def _extract_currency_tokens_from_amounts(text: str) -> set[str]:
    found: set[str] = set()
    for match in _AMOUNT_CURRENCY_RE.finditer(text or ""):
        token = match.group(1) or match.group(2) or match.group(3) or ""
        norm = _normalize_currency_token(token)
        if norm:
            found.add(norm)
    return found


def _header_lines_before_table(text: str) -> str:
    kept: list[str] = []
    for line in (text or "").splitlines():
        folded = fold_turkish(line)
        if not folded:
            continue
        if "tarih" in folded and any(tok in folded for tok in ("bakiye", "tutar", "aciklama")):
            break
        kept.append(line)
    return "\n".join(kept)


def _detect_pdf_currency(text: str) -> tuple[str, bool]:
    label_hits: set[str] = set()
    for match in _HEADER_CURRENCY_LABEL_RE.finditer(text or ""):
        norm = _normalize_currency_token(match.group(1))
        if norm:
            label_hits.add(norm)
    if len(label_hits) == 1:
        return next(iter(label_hits)), True
    if len(label_hits) > 1:
        return "TRY", False

    header_only = _header_lines_before_table(text)
    amount_hits = _extract_currency_tokens_from_amounts(header_only)
    if len(amount_hits) == 1:
        return next(iter(amount_hits)), True
    return "TRY", False


def _resolve_anchor_currency(
    anchor: _AnchorRow,
    header_currency: str,
    header_explicit: bool,
) -> tuple[str, bool]:
    if header_explicit:
        return header_currency, True
    line_hits = _extract_currency_tokens_from_amounts(_line_text(anchor.raw_words))
    if len(line_hits) == 1:
        return next(iter(line_hits)), True
    return header_currency, header_explicit


def _extract_pdf_metadata(text: str) -> dict[str, Any]:
    iban_m = SPLIT_IBAN_RE.search(text)
    iban = normalize_iban(iban_m.group(0)) if iban_m else ""
    acc_m = ACCOUNT_NO_RE.search(text)
    account_no = acc_m.group(1).strip() if acc_m else ""
    comp_m = OWN_COMPANY_RE.search(text)
    own_company = comp_m.group(1).strip(" :-") if comp_m else ""
    wd_m = TOTAL_WITHDRAW_RE.search(text)
    dp_m = TOTAL_DEPOSIT_RE.search(text)
    ob_m = OPENING_BAL_RE.search(text)
    header_currency, currency_explicit = _detect_pdf_currency(text)
    return {
        "iban": iban,
        "account_number": account_no,
        "own_company": own_company,
        "currency": header_currency,
        "currency_explicit": currency_explicit,
        "total_withdrawals": parse_pdf_amount(wd_m.group(1)) if wd_m else None,
        "total_deposits": parse_pdf_amount(dp_m.group(1)) if dp_m else None,
        "opening_balance": parse_pdf_amount(ob_m.group(1)) if ob_m else None,
    }


def _group_words_into_lines(
    words: list[dict[str, Any]],
    y_tol: float = 3.0,
) -> list[list[dict[str, Any]]]:
    if not words:
        return []
    ordered = sorted(words, key=lambda w: (float(w["top"]), float(w["x0"])))
    lines: list[list[dict[str, Any]]] = [[ordered[0]]]
    for word in ordered[1:]:
        prev_top = float(lines[-1][0]["top"])
        if abs(float(word["top"]) - prev_top) <= y_tol:
            lines[-1].append(word)
        else:
            lines.append([word])
    for line in lines:
        line.sort(key=lambda w: float(w["x0"]))
    return lines


def _line_text(line: list[dict[str, Any]]) -> str:
    return " ".join(str(w["text"]) for w in line).strip()


def _is_noise_line(text: str) -> bool:
    folded = fold_turkish(text)
    if not folded:
        return True
    return any(marker in folded for marker in SKIP_LINE_MARKERS)


def _find_header_band(
    lines: list[list[dict[str, Any]]],
    window_pt: float = 12.0,
) -> tuple[float, float, dict[str, tuple[float, float]]] | None:
    """2–3 satıra yayılan tablo başlığını `±12 pt` pencereyle birleştirip bulur."""
    role_keywords = {
        "date": ("tarih", "islem tarihi", "date"),
        "description": ("aciklama", "detay", "hareket", "description"),
        "amount": ("tutar", "islem tutari", "miktar", "amount"),
        "balance": ("bakiye", "balance"),
    }
    for idx, line in enumerate(lines):
        anchor_y = float(line[0]["top"])
        band_words: list[dict[str, Any]] = []
        y_min, y_max = anchor_y, float(line[0]["bottom"])
        for other in lines[max(0, idx - 2) : idx + 3]:
            oy = float(other[0]["top"])
            if abs(oy - anchor_y) <= window_pt:
                band_words.extend(other)
                y_min = min(y_min, oy)
                y_max = max(y_max, max(float(w["bottom"]) for w in other))
        folded_band = fold_turkish(" ".join(str(w["text"]) for w in band_words))
        hits = [role for role, kws in role_keywords.items() if any(kw in folded_band for kw in kws)]
        if "date" in hits and "balance" in hits and ("amount" in hits or "description" in hits):
            centers = _extract_header_centers(band_words, role_keywords)
            return y_min, y_max, centers
    return None


def _extract_header_centers(
    band_words: list[dict[str, Any]],
    role_keywords: dict[str, tuple[str, ...]],
) -> dict[str, tuple[float, float]]:
    centers: dict[str, tuple[float, float]] = {}
    for role, kws in role_keywords.items():
        matched = [w for w in band_words if any(kw in fold_turkish(str(w["text"])) for kw in kws)]
        if matched:
            x0 = min(float(w["x0"]) for w in matched)
            x1 = max(float(w["x1"]) for w in matched)
            centers[role] = (x0, x1)
    return centers


def _vertical_edge_positions(page: Any, header_bottom: float) -> list[float]:
    edges = getattr(page, "edges", None) or []
    xs: list[float] = []
    for edge in edges:
        if edge.get("orientation") != "v":
            continue
        if float(edge.get("bottom", 0)) < header_bottom:
            continue
        x0 = float(edge.get("x0", 0))
        if not xs or min(abs(x0 - prev) for prev in xs) > 4.0:
            xs.append(x0)
    return sorted(xs)


def _compute_column_bands(
    page: Any,
    header_bottom: float,
    centers: dict[str, tuple[float, float]],
) -> dict[str, tuple[float, float]]:
    """Sütun X bantlarını önce dikey çizgilerden, yoksa komşu başlık orta noktalarından çıkarır."""
    page_width = float(getattr(page, "width", 600.0) or 600.0)
    v_lines = _vertical_edge_positions(page, header_bottom)
    ordered_roles = sorted(centers.items(), key=lambda kv: (kv[1][0] + kv[1][1]) / 2.0)

    if len(v_lines) >= len(ordered_roles) + 1:
        bands: dict[str, tuple[float, float]] = {}
        for role, (x0, x1) in ordered_roles:
            mid = (x0 + x1) / 2.0
            left = max((vx for vx in v_lines if vx <= mid), default=0.0)
            right = min((vx for vx in v_lines if vx >= mid), default=page_width)
            bands[role] = (left, right)
        return bands

    bands = {}
    for idx, (role, (x0, x1)) in enumerate(ordered_roles):
        left = 0.0 if idx == 0 else (ordered_roles[idx - 1][1][1] + x0) / 2.0
        right = (
            page_width
            if idx == len(ordered_roles) - 1
            else (x1 + ordered_roles[idx + 1][1][0]) / 2.0
        )
        bands[role] = (left, right)
    return bands


def _assign_word_role(word: dict[str, Any], bands: dict[str, tuple[float, float]]) -> str:
    mid = (float(word["x0"]) + float(word["x1"])) / 2.0
    for role, (left, right) in bands.items():
        if left <= mid < right:
            return role
    return "description"


def _extract_anchor_from_line(
    line: list[dict[str, Any]],
    bands: dict[str, tuple[float, float]],
) -> tuple[date | None, Decimal | None, Decimal | None, str]:
    by_role: dict[str, list[str]] = {"date": [], "description": [], "amount": [], "balance": []}
    for word in line:
        role = _assign_word_role(word, bands)
        by_role.setdefault(role, []).append(str(word["text"]))

    date_val: date | None = None
    for token in by_role["date"]:
        if DATE_TOKEN_RE.match(token.strip()):
            date_val = parse_date(token.strip())
            if date_val is not None:
                break
    amount_val = _first_amount(by_role["amount"])
    balance_val = _first_amount(by_role["balance"])
    desc_text = " ".join(by_role["description"]).strip()
    return date_val, amount_val, balance_val, desc_text


def _first_amount(tokens: list[str]) -> Decimal | None:
    joined = " ".join(tokens).strip()
    if not joined:
        return None
    for tok in tokens:
        clean = tok.strip()
        if AMOUNT_TOKEN_RE.match(clean):
            parsed = parse_pdf_amount(clean)
            if parsed is not None:
                return parsed
    return parse_pdf_amount(joined)


def _attach_orphan_line(
    orphans: list[tuple[float, str]],
    anchors: list[_AnchorRow],
    prev_page_last: _AnchorRow | None,
) -> None:
    for y_pos, text in orphans:
        if not anchors:
            if prev_page_last is not None:
                prev_page_last.desc_parts.append(text)
            continue
        nearest = min(anchors, key=lambda a: abs(a.y_center - y_pos))
        # İlk satırın çok üstündeyse ve önceki sayfa sonu varsa sayfa geçiş devamıdır.
        if prev_page_last is not None and y_pos < anchors[0].y_center - 20.0:
            prev_page_last.desc_parts.append(text)
        else:
            nearest.desc_parts.append(text)


def _pair_column_events(
    pending_dates: list[tuple[float, date]],
    pending_amounts: list[tuple[float, Decimal]],
    pending_balances: list[tuple[float, Decimal]],
    *,
    y_window: float = 14.0,
) -> list[tuple[float, date, Decimal, Decimal | None]]:
    """Yakın Y koordinatlı tarih/tutar/bakiye değerlerini satır atlamadan 1-1 eşleştirir."""
    if not pending_dates or not pending_amounts:
        return []
    ordered_dates = sorted(pending_dates, key=lambda x: x[0])
    ordered_amounts = sorted(pending_amounts, key=lambda x: x[0])
    ordered_balances = sorted(pending_balances, key=lambda x: x[0])

    # Sıkışık blokta eşit sayıda tarih/tutar varsa doğrudan Y sırasıyla 1-1 eşle.
    if len(ordered_dates) == len(ordered_amounts):
        paired: list[tuple[float, date, Decimal, Decimal | None]] = []
        bal_used: set[int] = set()
        for idx, (dy, dt_val) in enumerate(ordered_dates):
            ay, amt_val = ordered_amounts[idx]
            if abs(dy - ay) > y_window * 2:
                continue
            bal_val = _claim_nearest_balance(dy, ordered_balances, bal_used, y_window)
            paired.append((dy, dt_val, amt_val, bal_val))
        return paired

    paired = []
    amt_used: set[int] = set()
    bal_used = set()
    for dy, dt_val in ordered_dates:
        amt_idx = _claim_nearest_idx(dy, ordered_amounts, amt_used, y_window)
        if amt_idx is None:
            continue
        amt_used.add(amt_idx)
        bal_val = _claim_nearest_balance(dy, ordered_balances, bal_used, y_window)
        paired.append((dy, dt_val, ordered_amounts[amt_idx][1], bal_val))
    return paired


def _claim_nearest_idx(
    target_y: float,
    events: list[tuple[float, Decimal]],
    used: set[int],
    y_window: float,
) -> int | None:
    best_idx: int | None = None
    best_dist = y_window + 0.001
    for idx, (ey, _) in enumerate(events):
        if idx in used:
            continue
        dist = abs(ey - target_y)
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    return best_idx


def _claim_nearest_balance(
    target_y: float,
    balances: list[tuple[float, Decimal]],
    used: set[int],
    y_window: float,
) -> Decimal | None:
    idx = _claim_nearest_idx(target_y, balances, used, y_window)
    if idx is None:
        return None
    used.add(idx)
    return balances[idx][1]


def _collect_page_events(
    data_lines: list[list[dict[str, Any]]],
    page_idx: int,
    bands: dict[str, tuple[float, float]],
) -> tuple[
    list[_AnchorRow],
    list[tuple[float, str]],
    list[tuple[float, date]],
    list[tuple[float, Decimal]],
    list[tuple[float, Decimal]],
]:
    anchors: list[_AnchorRow] = []
    orphans: list[tuple[float, str]] = []
    pending_dates: list[tuple[float, date]] = []
    pending_amounts: list[tuple[float, Decimal]] = []
    pending_balances: list[tuple[float, Decimal]] = []
    for line in data_lines:
        raw_text = _line_text(line)
        if _is_noise_line(raw_text):
            continue
        dt_val, amt_val, bal_val, desc_text = _extract_anchor_from_line(line, bands)
        y_center = (float(line[0]["top"]) + float(line[0]["bottom"])) / 2.0
        if dt_val is not None and amt_val is not None:
            anchors.append(
                _AnchorRow(
                    page_idx=page_idx,
                    y_center=y_center,
                    txn_date=dt_val,
                    amount=amt_val,
                    balance=bal_val,
                    desc_parts=[desc_text] if desc_text else [],
                    raw_words=line,
                )
            )
            continue
        if dt_val is not None:
            pending_dates.append((y_center, dt_val))
        if amt_val is not None:
            pending_amounts.append((y_center, amt_val))
        if bal_val is not None:
            pending_balances.append((y_center, bal_val))
        if desc_text:
            orphans.append((y_center, desc_text))
    return anchors, orphans, pending_dates, pending_amounts, pending_balances


def _extract_page_anchors(
    page: Any,
    page_idx: int,
    fallback_bands: dict[str, tuple[float, float]] | None,
    prev_page_last: _AnchorRow | None,
) -> tuple[list[_AnchorRow], dict[str, tuple[float, float]] | None]:
    words = page.extract_words(x_tolerance=1.1, y_tolerance=3.0, keep_blank_chars=False)
    lines = _group_words_into_lines(words)
    if not lines:
        return [], fallback_bands

    header = _find_header_band(lines)
    if header is not None:
        _, header_bottom, centers = header
        bands = _compute_column_bands(page, header_bottom, centers)
        data_lines = [ln for ln in lines if float(ln[0]["top"]) > header_bottom + 1.0]
    else:
        bands = fallback_bands
        data_lines = lines
    if bands is None:
        return [], None

    anchors, orphans, pending_dates, pending_amounts, pending_balances = _collect_page_events(
        data_lines,
        page_idx,
        bands,
    )
    for py, p_dt, p_amt, p_bal in _pair_column_events(
        pending_dates,
        pending_amounts,
        pending_balances,
    ):
        anchors.append(
            _AnchorRow(
                page_idx=page_idx,
                y_center=py,
                txn_date=p_dt,
                amount=p_amt,
                balance=p_bal,
                desc_parts=[],
                raw_words=[],
            )
        )
    anchors.sort(key=lambda a: a.y_center)
    _attach_orphan_line(orphans, anchors, prev_page_last)
    return anchors, bands


def _detect_reverse_order(anchors: list[_AnchorRow]) -> bool:
    if len(anchors) < 2:
        return False
    fwd_ok = rev_ok = 0
    for idx in range(len(anchors) - 1):
        cur, nxt = anchors[idx], anchors[idx + 1]
        if cur.balance is None or nxt.balance is None:
            continue
        abs_cur, abs_nxt = abs(cur.amount), abs(nxt.amount)
        if (
            abs((cur.balance + abs_nxt) - nxt.balance) <= BALANCE_TOLERANCE
            or abs((cur.balance - abs_nxt) - nxt.balance) <= BALANCE_TOLERANCE
        ):
            fwd_ok += 1
        if (
            abs((nxt.balance + abs_cur) - cur.balance) <= BALANCE_TOLERANCE
            or abs((nxt.balance - abs_cur) - cur.balance) <= BALANCE_TOLERANCE
        ):
            rev_ok += 1
    return rev_ok > fwd_ok


def validate_and_fix_running_balance(
    rows: list[StatementRow],
    *,
    opening_balance: Decimal | None = None,
    total_withdrawals: Decimal | None = None,
    total_deposits: Decimal | None = None,
    statement_name: str = "",
) -> tuple[list[StatementRow], list[str]]:
    """Kronolojik yürüyen bakiyeyi doğrular; düşen `-` işaretini düzeltir, kırıkta hata verir."""
    warnings: list[str] = []
    if not rows:
        return rows, warnings

    fixed: list[StatementRow] = list(rows)
    prev_balance = opening_balance
    for idx, row in enumerate(fixed):
        if row.balance is None:
            continue
        if prev_balance is None:
            prev_balance = row.balance
            continue
        abs_amt = abs(row.amount)
        expected_in = prev_balance + abs_amt
        expected_out = prev_balance - abs_amt
        diff_in = abs(expected_in - row.balance)
        diff_out = abs(expected_out - row.balance)
        diff_expected = diff_in if row.direction == "in" else diff_out

        if diff_expected <= BALANCE_TOLERANCE:
            prev_balance = row.balance
            continue
        if row.direction == "in" and diff_out <= BALANCE_TOLERANCE and diff_in > BALANCE_TOLERANCE:
            fixed[idx] = replace(row, amount=-abs_amt, direction="out")
            warnings.append(
                f"Satır {row.row_index}: Eksik '-' işareti bakiyeden ÇIKIŞ olarak düzeltildi"
            )
            prev_balance = row.balance
            continue
        raise PdfBalanceValidationError(
            f"PDF yürüyen bakiye doğrulaması başarısız ({statement_name}, satır {row.row_index}): "
            f"önceki={prev_balance}, tutar={row.amount}, yeni={row.balance}"
        )

    _cross_check_totals(fixed, total_withdrawals, total_deposits, warnings)
    return fixed, warnings


def _cross_check_totals(
    rows: list[StatementRow],
    total_withdrawals: Decimal | None,
    total_deposits: Decimal | None,
    warnings: list[str],
) -> None:
    if total_withdrawals is not None:
        calc_out = sum((r.abs_amount for r in rows if r.direction == "out"), Decimal("0.00"))
        if abs(calc_out - abs(total_withdrawals)) > BALANCE_TOLERANCE:
            warnings.append(
                f"Toplam Çekilen farkı: PDF={abs(total_withdrawals)}, okunan={calc_out}"
            )
    if total_deposits is not None:
        calc_in = sum((r.abs_amount for r in rows if r.direction == "in"), Decimal("0.00"))
        if abs(calc_in - abs(total_deposits)) > BALANCE_TOLERANCE:
            warnings.append(f"Toplam Yatırılan farkı: PDF={abs(total_deposits)}, okunan={calc_in}")


def _has_sufficient_digital_text(pages: list[Any], min_chars: int) -> bool:
    total = 0
    for page in pages:
        text = page.extract_text() or ""
        total += len(_WHITESPACE_RE.sub("", text))
        if total >= min_chars:
            return True
    return False


def read_pdf_statement(path: Path) -> PdfReadResult:
    """Dijital banka ekstresi PDF dosyasını koordinat + bakiye kapısı ile okur."""
    with pdfplumber.open(path) as pdf:
        first_text = pdf.pages[0].extract_text() or "" if pdf.pages else ""
        first_len = len(_WHITESPACE_RE.sub("", first_text))
        is_digital = first_len >= MIN_DIGITAL_TEXT_CHARS or _has_sufficient_digital_text(
            pdf.pages[1:], MIN_DIGITAL_TEXT_CHARS - first_len
        )
        if not is_digital:
            return PdfReadResult(
                rows=[],
                header_text=first_text,
                warnings=(SCANNED_PDF_WARNING,),
                is_scanned=True,
            )

        meta = _extract_pdf_metadata(first_text)
        all_anchors: list[_AnchorRow] = []
        bands: dict[str, tuple[float, float]] | None = None
        for page_idx, page in enumerate(pdf.pages):
            prev_last = all_anchors[-1] if all_anchors else None
            page_anchors, bands = _extract_page_anchors(page, page_idx, bands, prev_last)
            all_anchors.extend(page_anchors)

    if _detect_reverse_order(all_anchors):
        all_anchors.reverse()

    rows: list[StatementRow] = []
    unresolved_fx = False
    for idx, anchor in enumerate(all_anchors, start=1):
        raw_desc = " ".join(p for p in anchor.desc_parts if p).strip()
        direction = "out" if anchor.amount < 0 else "in"
        party, clean_desc = build_clean_description(
            raw_desc,
            own_company=meta["own_company"],
            direction=direction,
        )
        _, fx_rate = extract_exchange_rate(raw_desc)
        row_currency, row_currency_explicit = _resolve_anchor_currency(
            anchor,
            meta["currency"],
            meta["currency_explicit"],
        )
        if not row_currency_explicit and _FX_MENTION_RE.search(_line_text(anchor.raw_words)):
            unresolved_fx = True
        rows.append(
            StatementRow(
                row_index=idx,
                txn_date=anchor.txn_date,
                description=raw_desc,
                amount=anchor.amount,
                direction=direction,  # type: ignore[arg-type]
                currency=row_currency,
                balance=anchor.balance,
                counterparty=party,
                sanitized_description=clean_desc,
                exchange_rate=fx_rate,
                source_file=path.name,
                currency_explicit=row_currency_explicit,
            )
        )

    validated, warnings = validate_and_fix_running_balance(
        rows,
        opening_balance=meta["opening_balance"],
        total_withdrawals=meta["total_withdrawals"],
        total_deposits=meta["total_deposits"],
        statement_name=path.name,
    )
    if (
        unresolved_fx or (not meta["currency_explicit"] and _FX_MENTION_RE.search(first_text))
    ) and _PDF_FX_UNRESOLVED_WARNING not in warnings:
        warnings.append(_PDF_FX_UNRESOLVED_WARNING)
    return PdfReadResult(
        rows=validated,
        header_text=first_text,
        own_company=meta["own_company"],
        iban=meta["iban"],
        account_number=meta["account_number"],
        opening_balance=meta["opening_balance"],
        total_withdrawals=meta["total_withdrawals"],
        total_deposits=meta["total_deposits"],
        warnings=tuple(warnings),
        is_scanned=False,
    )
