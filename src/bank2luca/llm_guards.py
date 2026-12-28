"""Post-LLM deterministik güvenlik filtreleri (ana hesap, çapraz banka, sıkı cari eşleşme)."""

from __future__ import annotations

import re

from bank2luca.bank_registry import find_bank_keys_in_text, strip_intermediary_bank_names
from bank2luca.chart import ChartOfAccounts, is_closed_account
from bank2luca.models import MatchDecision, StatementRow
from bank2luca.normalization import (
    extract_core_company_tokens,
    extract_distinctive_tokens,
    fuzzy_token_overlap,
)
from bank2luca.reversal_pairs import REVERSAL_PREFIX_RE
from bank2luca.rules_engine import (
    is_bank_fee_description,
    is_bank_refund_description,
    is_forbidden_personnel_770,
    is_fx_deal_description,
    is_loan_installment_or_penalty_description,
    is_masked_card_payment_description,
    is_self_company_virman_text,
)
from bank2luca.sanitizer import is_same_company_sender_and_receiver
from bank2luca.tabular import fold_turkish

_REPO_WORD_RE = re.compile(r"\brepo\b")
CARI_STRICT_PREFIXES = (
    "120",
    "320",
    "196",
    "331",
    "431",
    "336",
    "159",
    "340",
    "349",
    "127",
    "329",
    "339",
    "136",
)
GENERIC_SECTOR_WORDS = frozenset(
    {
        "lojistik",
        "metalurji",
        "nak",
        "nakliyat",
        "nakliye",
        "insaat",
        "otomotiv",
        "enerji",
        "gida",
        "tekstil",
        "muhendislik",
        "grup",
        "holding",
    }
)


def _violates_bank_cross_check(
    row: StatementRow,
    account_name: str,
    chart: ChartOfAccounts,
    bank_account_code: str,
) -> bool:
    if not bank_account_code and not row.source_file:
        return False
    stmt_banks = chart.detect_account_bank_keys(bank_account_code)
    if not stmt_banks and row.source_file:
        stmt_banks = find_bank_keys_in_text(row.source_file)
    cand_banks = find_bank_keys_in_text(account_name)
    return bool(stmt_banks and cand_banks and not (stmt_banks & cand_banks))


def violates_cari_name_match(
    row: StatementRow,
    code: str,
    account_name: str,
    own_company_name: str,
) -> bool:
    """Cari hesap adının açıklamadaki ayırt edici kelimelerle tutarsız olup olmadığını döndürür."""
    if not code.startswith(CARI_STRICT_PREFIXES):
        return False
    acc_tokens = extract_distinctive_tokens(strip_intermediary_bank_names(account_name))
    if not acc_tokens:
        return True
    desc_clean = strip_intermediary_bank_names(
        f"{row.counterparty} {row.description} {row.sanitized_description}"
    )
    desc_tokens = extract_distinctive_tokens(desc_clean)
    if own_company_name:
        desc_tokens -= extract_core_company_tokens(own_company_name)
    overlap = fuzzy_token_overlap(acc_tokens, desc_tokens) - GENERIC_SECTOR_WORDS
    if len(acc_tokens) >= 2:
        return len(overlap) < 2
    return len(overlap) < 1


def _violates_third_party_102_guard(
    row: StatementRow,
    code: str,
    own_company_name: str,
    *,
    is_self_parties: bool = False,
) -> bool:
    if not code.startswith("102") or is_self_parties or is_fx_deal_description(row.description):
        return False
    if not row.counterparty:
        return False
    cp_tokens = extract_core_company_tokens(row.counterparty)
    if not cp_tokens:
        return False
    if not own_company_name:
        return True
    own_tokens = extract_core_company_tokens(own_company_name)
    return bool(own_tokens and len(cp_tokens & own_tokens) / len(cp_tokens) < 0.75)


def _violates_semantic_llm_guard(
    row: StatementRow,
    code: str,
    name: str,
) -> bool:
    desc_low = fold_turkish(row.description)
    if row.direction == "in" and code.startswith(("254", "255", "257")):
        return True
    if row.direction == "out" and code.startswith("190") and "vergi dairesi" in desc_low:
        return True
    if (
        row.direction == "out"
        and code.startswith("780")
        and "vadeli" in desc_low
        and "temdit" in desc_low
    ):
        return True
    if is_fx_deal_description(row.description) and code.startswith(
        ("600", "120", "320", "193", "360")
    ):
        return True
    if is_bank_fee_description(row.description) and (
        code.startswith(("180", "120", "320", "600"))
        or (code.startswith("770") and is_forbidden_personnel_770(name))
    ):
        return True
    if REVERSAL_PREFIX_RE.search(row.description or "") and code.startswith("649"):
        return True
    if (
        row.direction == "in"
        and code.startswith("780")
        and (
            any(w in desc_low for w in ("faiz", "temdit", "vadeli"))
            or ("antrepo" not in desc_low and _REPO_WORD_RE.search(desc_low) is not None)
        )
    ):
        return True
    if (
        row.direction == "out"
        and code.startswith(("120", "320"))
        and is_loan_installment_or_penalty_description(row.description)
    ):
        return True
    if (
        row.direction == "out"
        and code.startswith("102")
        and is_masked_card_payment_description(row.description)
    ):
        return True
    return _violates_insurance_refund_guard(desc_low, code, name) or (
        is_bank_refund_description(row.description) and code.startswith(("300", "400"))
    )


def _violates_insurance_refund_guard(desc_low: str, code: str, name: str) -> bool:
    is_cancel_or_refund = "iptal" in desc_low or "iade" in desc_low
    is_damage_claim = "hasar" in desc_low or "tazminat" in desc_low
    if not is_cancel_or_refund or is_damage_claim:
        return False
    name_low = fold_turkish(name)
    return code.startswith("679") or "tazminat" in name_low or "hasar" in name_low


def _is_invalid_target_account(
    code: str,
    name: str,
    chart: ChartOfAccounts,
    bank_account_code: str,
) -> bool:
    if bank_account_code and code == bank_account_code.strip():
        return True
    if is_closed_account(name):
        return True
    return len(chart) > 0 and not chart.is_leaf_code(code)


def validate_post_llm_decision(
    row: StatementRow,
    decision: MatchDecision,
    chart: ChartOfAccounts,
    *,
    own_company_name: str = "",
    bank_account_code: str = "",
) -> MatchDecision | None:
    """LLM önerisini deterministik güvenlik filtrelerinden geçirir; hatalıysa reddeder."""
    code = decision.account_code.strip()
    name = decision.account_name or chart.name_of(code)
    if _is_invalid_target_account(code, name, chart, bank_account_code):
        return None
    is_102 = code.startswith("102")
    is_cari_120_320 = code.startswith(("120", "320"))
    is_self_parties = bool(
        own_company_name
        and (is_102 or is_cari_120_320)
        and is_same_company_sender_and_receiver(row.description, own_company_name)
    )
    if not (is_102 and is_self_parties) and _violates_bank_cross_check(
        row, name, chart, bank_account_code
    ):
        return None
    if _violates_third_party_102_guard(
        row,
        code,
        own_company_name,
        is_self_parties=is_self_parties,
    ):
        return None
    if violates_cari_name_match(row, code, name, own_company_name):
        return None
    if (
        own_company_name
        and is_cari_120_320
        and is_self_company_virman_text(
            row.description,
            own_company_name,
            row.counterparty,
            chart=chart,
            is_self_parties=is_self_parties,
        )
    ):
        return None
    if _violates_semantic_llm_guard(row, code, name):
        return None
    if (row.currency or "TRY").upper() != "TRY" and code.startswith(("120", "320")):
        acc_curr, acc_explicit = chart.account_currency(code)
        if not (acc_explicit and acc_curr == row.currency.upper()):
            return None
    return decision
