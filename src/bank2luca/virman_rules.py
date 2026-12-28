"""Şirket içi 102↔102 virman, TCMB banka kodu ve döviz alım/satım kuralları."""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import lru_cache

from bank2luca.bank_registry import (
    account_matches_bank_keys,
    find_bank_keys_in_text,
    lookup_bank_by_code,
    lookup_bank_from_iban,
    strip_intermediary_bank_names,
)
from bank2luca.chart import ChartOfAccounts, match_bank_by_iban
from bank2luca.models import UNMATCHED_FALLBACK_CODE, AccountInfo, MatchDecision, StatementRow
from bank2luca.normalization import (
    extract_account_ref_suffixes,
    extract_core_company_tokens,
    extract_ibans,
    strip_counterpart_noise,
)
from bank2luca.sanitizer import (
    FX_DEAL_KEYWORD_RE,
    extract_fx_exchange_details,
    is_same_company_sender_and_receiver,
)
from bank2luca.tabular import fold_turkish

GOND_BANK_CODE_RE = re.compile(
    r"(?:g[öo]nd\.?\s*bank\.?\s*kodu|bank\.?\s*kodu|banka\s*kodu)\s*[:=]\s*(\d{1,4})",
    re.IGNORECASE,
)


DASHED_TCMB_CODE_RE = re.compile(r"-(\d{4})-\d{4,6}-")
MASKED_CARD_VIRMAN_RE = re.compile(r"\b\d{4}\*{4,8}\d{4}\b")
_ACCOUNT_DIGITS_RE = re.compile(r"\d{3,16}")
_VIRMAN_GENERIC_TOKENS = frozenset(
    {
        "virman",
        "hesap",
        "arasi",
        "hesaplar",
        "hesaplarim",
        "arasinda",
        "kendi",
        "sirket",
        "para",
        "isteme",
        "transfer",
        "vadesiz",
        "vadeli",
        "doviz",
        "try",
        "tl",
        "usd",
        "eur",
        "gbp",
        "chf",
        "nolu",
        "numarali",
        "sorgu",
        "referans",
        "no",
    }
)


def extract_tcmb_bank_token(text: str) -> str | None:
    """`Gönd.Bank.Kodu= 15`, `Bank.Kodu= 15` veya `-0210-90001-` -> TCMB banka anahtarı."""
    match = GOND_BANK_CODE_RE.search(text or "")
    if match:
        bank = lookup_bank_by_code(match.group(1).zfill(4))
        if bank is not None:
            return bank.key
    dash_match = DASHED_TCMB_CODE_RE.search(text or "")
    if dash_match:
        bank = lookup_bank_by_code(dash_match.group(1).zfill(4))
        if bank is not None:
            return bank.key
    return None


VIRMAN_EXCLUSION_KEYWORDS: tuple[str, ...] = (
    # Maaş / personel
    "maas",
    "ucret",
    "personel",
    "avans",
    "sgk",
    "kidem",
    "ihbar",
    # POS / Kart
    "pos",
    "uye isyeri",
    "debit",
    "kart",
    "takas",
    "blokaj",
    "akpos",
    # Masraf / vergi / kredi / faiz
    "masraf",
    "komisyon",
    "bsmv",
    "kkdf",
    "eft ucret",
    "havale ucret",
    "vergi",
    "kredi",
    "faiz",
    "stopaj",
    "teminat",
    "mektup",
)


EXPLICIT_VIRMAN_KEYWORDS: tuple[str, ...] = (
    "virman",
    "hesap arasi",
    "hesaplar arasi",
    "kendi hesab",
    "sirket hesabina",
    "hesaplarim arasinda",
)


def is_fx_deal_description(text: str) -> bool:
    """Açıklamanın döviz alış/satış/efektif/kambiyo/arbitraj işlemi olup olmadığını döndürür."""
    return bool(text and FX_DEAL_KEYWORD_RE.search(text))


def _has_virman_exclusion(text: str) -> bool:
    raw = text or ""
    if MASKED_CARD_VIRMAN_RE.search(raw):
        return True
    folded = fold_turkish(raw)
    return any(kw in folded for kw in VIRMAN_EXCLUSION_KEYWORDS)


def _has_explicit_virman_keyword(text: str) -> bool:
    folded = fold_turkish(text or "")
    return any(kw in folded for kw in EXPLICIT_VIRMAN_KEYWORDS)


def _has_third_party_iban(
    text: str,
    chart: ChartOfAccounts | None,
) -> bool:
    ibans = extract_ibans(text)
    if not ibans or chart is None or len(chart) == 0:
        return False
    open_102 = chart.leaf_accounts("102")
    for iban in ibans:
        if _match_own_102_by_iban(iban, chart, open_102) is not None:
            continue
        return True
    return False


def _match_own_102_by_iban(
    iban: str,
    chart: ChartOfAccounts,
    open_102: list[AccountInfo],
) -> AccountInfo | None:
    """Tam IBAN'ı yalnızca aynı bankadaki açık `102.*` hesaplarıyla güvenli eşleştirir."""
    direct = match_bank_by_iban(iban, chart)
    if direct is not None:
        return direct
    iban_bank = lookup_bank_from_iban(iban)
    if iban_bank is None:
        return None
    return _pick_102_by_account_suffix(
        iban[-12:],
        open_102,
        bank_keys={iban_bank.key},
        min_width=4,
    )


def _has_third_party_text_tokens(text: str, own_company_name: str) -> bool:
    """Kendi unvan ve banka/dolgu temizliği sonrası yabancı firma/kişi kelimesi kaldı mı?"""
    cleaned = strip_counterpart_noise(
        strip_intermediary_bank_names(text),
        own_company_name=own_company_name,
    )
    tokens = extract_core_company_tokens(cleaned) - _VIRMAN_GENERIC_TOKENS
    return len(tokens) >= 2


_ICRA_OFFICE_PHRASES = ("icra dairesi", "icra mudurlugu")


def _has_icra_office_signal(text: str) -> bool:
    folded = fold_turkish(text or "")
    return any(phrase in folded for phrase in _ICRA_OFFICE_PHRASES)


@lru_cache(maxsize=256)
def _virman_tag_re(tag: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![a-z0-9]){re.escape(tag)}(?![a-z0-9])")


def _has_local_virman_tag(text: str, local_virman_tags: Sequence[str]) -> bool:
    if not local_virman_tags:
        return False
    folded = fold_turkish(text or "")
    return any(
        tag and _virman_tag_re(fold_turkish(tag)).search(folded) is not None
        for tag in local_virman_tags
    )


def _matches_own_company_text(text: str, own_company_name: str, counterparty: str) -> bool:
    if not own_company_name:
        return False
    own_tokens = extract_core_company_tokens(own_company_name)
    if len(own_tokens) < 2:
        return False
    text_tokens = extract_core_company_tokens(text)
    if len(own_tokens & text_tokens) < min(2, len(own_tokens)):
        return False
    if counterparty:
        cp_tokens = extract_core_company_tokens(counterparty)
        if cp_tokens and len(cp_tokens & own_tokens) / len(cp_tokens) < 0.75:
            return False
    return not _has_third_party_text_tokens(text, own_company_name)


def is_self_company_virman_text(
    text: str,
    own_company_name: str,
    counterparty: str = "",
    *,
    chart: ChartOfAccounts | None = None,
    is_self_parties: bool | None = None,
    local_virman_tags: Sequence[str] = (),
) -> bool:
    """Gönderen ve alıcı aynı/kendi şirketimizse veya kanıtlı virman sinyali varsa True."""
    if MASKED_CARD_VIRMAN_RE.search(text or "") or _has_icra_office_signal(text):
        return False
    # Alıcı ve gönderici ikisi de işlenen şirket ise açıklama içeriği önemsizdir.
    if is_self_parties is None:
        is_self_parties = bool(
            own_company_name and is_same_company_sender_and_receiver(text, own_company_name)
        )
    if is_self_parties:
        return True
    if _has_virman_exclusion(text) or _has_third_party_iban(text, chart):
        return False
    if _has_explicit_virman_keyword(text) or _has_local_virman_tag(text, local_virman_tags):
        return True
    return _matches_own_company_text(text, own_company_name, counterparty)


def _has_foreign_counterparty(counterparty: str, own_company_name: str) -> bool:
    if not counterparty or not own_company_name:
        return False
    own_tokens = extract_core_company_tokens(own_company_name)
    cp_tokens = extract_core_company_tokens(counterparty)
    return bool(cp_tokens and own_tokens and len(cp_tokens & own_tokens) / len(cp_tokens) < 0.75)


def _match_virman_by_bank_code(
    description: str,
    open_102: list[AccountInfo],
    target_curr: str,
    *,
    allow_bank_name: bool = False,
) -> MatchDecision | None:
    bank_tokens: set[str] = set()
    tcmb_token = extract_tcmb_bank_token(description)
    if tcmb_token:
        bank_tokens.add(tcmb_token)
    elif allow_bank_name or _has_explicit_virman_keyword(description):
        bank_tokens.update(find_bank_keys_in_text(description))
    if not bank_tokens:
        return None
    cands = [
        a
        for a in open_102
        if account_matches_bank_keys(f"{a.code} {a.name}", bank_tokens)
        and (a.currency or "TRY").upper() == target_curr
    ]
    if len(cands) != 1:
        return None
    token_lbl = ",".join(sorted(bank_tokens))
    return MatchDecision(
        account_code=cands[0].code,
        account_name=cands[0].name,
        source="rule",
        confidence=0.92,
        reason=f"Şirket içi virman (banka/TCMB kodu: {token_lbl})",
        review_required=False,
        rule_id="self_company_virman",
    )


def _pick_102_by_account_suffix(
    text: str,
    open_102: list[AccountInfo],
    *,
    bank_keys: set[str] | None = None,
    min_width: int = 3,
) -> AccountInfo | None:
    suffixes = extract_account_ref_suffixes(text)
    if not suffixes:
        return None
    pool = (
        [a for a in open_102 if account_matches_bank_keys(f"{a.code} {a.name}", bank_keys)]
        if bank_keys
        else open_102
    )
    if not pool:
        return None
    # En uzun sonekten (6 -> min_width) başlayarak tam token/kuyruk eşleşmesi ara.
    pool_digits = [(acc, _ACCOUNT_DIGITS_RE.findall(f"{acc.code} {acc.name}")) for acc in pool]
    widths = tuple(w for w in (6, 5, 4, 3) if w >= min_width)
    for width in widths:
        width_suffixes = {s for s in suffixes if len(s) == width}
        if not width_suffixes:
            continue
        hits = [
            acc
            for acc, acc_digits in pool_digits
            if any(d == suf or d.endswith(suf) for d in acc_digits for suf in width_suffixes)
        ]
        if len(hits) == 1:
            return hits[0]
    return None


def _confirm_virman_by_evidence(
    row: StatementRow,
    chart: ChartOfAccounts,
    open_102: list[AccountInfo],
    bank_account_code: str,
    opposite_102_code: str | None,
) -> MatchDecision | None:
    if (
        opposite_102_code
        and opposite_102_code != bank_account_code
        and (len(chart) == 0 or opposite_102_code in {a.code for a in open_102})
    ):
        return MatchDecision(
            account_code=opposite_102_code,
            account_name=chart.name_of(opposite_102_code),
            source="rule",
            confidence=0.96,
            reason="Şirket içi virman (karşı 102.* kaydı eşleşti)",
            review_required=False,
            rule_id="self_company_virman",
        )
    for iban in extract_ibans(row.description):
        hit = _match_own_102_by_iban(iban, chart, open_102)
        if hit is not None and hit.code != bank_account_code:
            return MatchDecision(
                account_code=hit.code,
                account_name=hit.name,
                source="rule",
                confidence=0.95,
                reason="Şirket içi virman (IBAN eşleşmesi)",
                review_required=False,
                rule_id="self_company_virman",
            )
    return None


def match_self_company_virman(
    row: StatementRow,
    chart: ChartOfAccounts,
    *,
    own_company_name: str = "",
    bank_account_code: str = "",
    opposite_102_code: str | None = None,
    local_virman_tags: Sequence[str] = (),
) -> MatchDecision | None:
    """Yalnızca kanıtlı (a/b/c) şirket içi virmanları deterministik `102.*` olarak çözer."""
    if MASKED_CARD_VIRMAN_RE.search(row.description or "") or _has_icra_office_signal(
        row.description
    ):
        return None
    has_local_tag = _has_local_virman_tag(row.description, local_virman_tags)
    both_self_parties = bool(
        own_company_name and is_same_company_sender_and_receiver(row.description, own_company_name)
    )
    if (
        not both_self_parties
        and not has_local_tag
        and (
            _has_virman_exclusion(row.description) or _has_third_party_iban(row.description, chart)
        )
    ):
        return None

    target_curr = (row.currency or "TRY").upper()
    open_102 = [a for a in chart.leaf_accounts("102") if a.code != bank_account_code]

    # (a/b1) Karşı 102.* kaydı veya kendi IBAN'ımız kanıtlıysa gürültülü counterparty engellemez.
    proven = _confirm_virman_by_evidence(row, chart, open_102, bank_account_code, opposite_102_code)
    if proven is not None:
        return proven

    # Zayıf sonek (b2) ve metin/banka kodu (c) çıkarımlarında 3. parti counterparty engeli korunur
    if not both_self_parties and _has_foreign_counterparty(row.counterparty, own_company_name):
        return None

    suffix_hit = _pick_102_by_account_suffix(
        row.description,
        open_102,
        bank_keys=chart.detect_account_bank_keys(bank_account_code) or None,
        min_width=4,
    )
    if suffix_hit is not None:
        return MatchDecision(
            account_code=suffix_hit.code,
            account_name=suffix_hit.name,
            source="rule",
            confidence=0.93,
            reason="Şirket içi virman (hesap no / sonek eşleşmesi)",
            review_required=False,
            rule_id="self_company_virman",
        )

    # (c) Alıcı/gönderici, yerel etiket veya açık virman ibaresi + tekil banka/TCMB kodu
    if (
        not both_self_parties
        and not has_local_tag
        and not is_self_company_virman_text(
            row.description,
            own_company_name,
            row.counterparty,
            chart=chart,
            is_self_parties=False,
            local_virman_tags=local_virman_tags,
        )
    ):
        return None
    return _match_virman_by_bank_code(
        row.description,
        open_102,
        target_curr,
        allow_bank_name=bool(own_company_name or has_local_tag),
    )


def match_fx_transfer_102(
    row: StatementRow,
    chart: ChartOfAccounts,
    bank_account_code: str,
    *,
    opposite_102_code: str | None = None,
) -> MatchDecision | None:
    if not is_fx_deal_description(row.description):
        return None
    open_102 = [a for a in chart.leaf_accounts("102") if a.code != bank_account_code]
    # (a) cross_statement_index / booked_ledger üzerinden karşı 102.*
    if (
        opposite_102_code
        and opposite_102_code != bank_account_code
        and opposite_102_code in {a.code for a in open_102}
    ):
        return MatchDecision(
            account_code=opposite_102_code,
            account_name=chart.name_of(opposite_102_code),
            source="rule",
            confidence=0.96,
            reason="Döviz alım/satım (karşı 102.* kaydı eşleşti)",
            review_required=True,
            rule_id="fx_exchange_cross_102",
        )
    # (b) IBAN veya hesap no / son-hane soneki (aynı banka içinde tekil açık 102.*)
    details = extract_fx_exchange_details(row.description)
    if details is not None:
        for iban in details["ibans"]:
            candidate = match_bank_by_iban(iban, chart)
            if candidate is not None and candidate.code != bank_account_code:
                return MatchDecision(
                    account_code=candidate.code,
                    account_name=candidate.name,
                    source="rule",
                    confidence=0.95,
                    reason="Döviz alım/satım IBAN eşleşmesi",
                    review_required=True,
                    rule_id="fx_exchange_iban_102",
                )
    bank_keys = chart.detect_account_bank_keys(bank_account_code) if bank_account_code else set()
    suffix_hit = _pick_102_by_account_suffix(
        row.description,
        open_102,
        bank_keys=bank_keys or None,
    )
    if suffix_hit is not None:
        return MatchDecision(
            account_code=suffix_hit.code,
            account_name=suffix_hit.name,
            source="rule",
            confidence=0.94,
            reason="Döviz alım/satım (hesap no / sonek eşleşmesi)",
            review_required=True,
            rule_id="fx_exchange_suffix_102",
        )
    # (c) Aynı bankaya ait tekil açık karşı-döviz 102.*
    same_bank_hit = _pick_same_bank_fx_counter_102(row, chart, bank_account_code)
    if same_bank_hit is not None:
        return MatchDecision(
            account_code=same_bank_hit.code,
            account_name=same_bank_hit.name,
            source="rule",
            confidence=0.90,
            reason="Döviz alım/satım (aynı bankada karşı 102.*)",
            review_required=True,
            rule_id="fx_exchange_102",
        )
    return MatchDecision(
        account_code=UNMATCHED_FALLBACK_CODE,
        source="unmatched",
        confidence=0.0,
        reason="Döviz alım/satım — karşı 102.* hesabı netleştirilmeli",
        review_required=True,
        rule_id="fx_exchange_ambig",
    )


def _pick_same_bank_fx_counter_102(
    row: StatementRow,
    chart: ChartOfAccounts,
    bank_account_code: str,
) -> AccountInfo | None:
    if not bank_account_code:
        return None
    bank_keys = chart.detect_account_bank_keys(bank_account_code)
    if not bank_keys:
        return None
    row_curr = (row.currency or "TRY").upper()
    open_102 = [
        a
        for a in chart.leaf_accounts("102")
        if a.code != bank_account_code
        and account_matches_bank_keys(f"{a.code} {a.name}", bank_keys)
    ]
    if row_curr != "TRY":
        try_cands = [a for a in open_102 if (a.currency or "TRY").upper() == "TRY"]
        if len(try_cands) == 1:
            return try_cands[0]
        vadesiz_try = [a for a in try_cands if "vadeli" not in fold_turkish(a.name)]
        return vadesiz_try[0] if len(vadesiz_try) == 1 else None
    fx_cands = [a for a in open_102 if (a.currency or "TRY").upper() != "TRY"]
    desc_upper = row.description.upper()
    explicit_fx = [a for a in fx_cands if (a.currency or "").upper() in desc_upper]
    if len(explicit_fx) == 1:
        return explicit_fx[0]
    return fx_cands[0] if len(fx_cands) == 1 else None
