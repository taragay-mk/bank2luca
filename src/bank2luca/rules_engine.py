"""TOML tabanlı kural motoru (`default_rules.toml` + opsiyonel yerel kurallar)."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from bank2luca.assets import load_default_rules_data
from bank2luca.bank_registry import (
    account_matches_bank_keys,
    find_bank_keys_in_text,
    lookup_bank_by_code,
)
from bank2luca.chart import (
    ChartOfAccounts,
    is_closed_account,
    match_bank_by_iban,
)
from bank2luca.memory import MemoryStore
from bank2luca.models import (
    UNMATCHED_FALLBACK_CODE,
    AccountInfo,
    MatchDecision,
    Rule,
    StatementRow,
)
from bank2luca.normalization import (
    extract_account_ref_suffixes,
    extract_core_company_tokens,
    extract_ibans,
)
from bank2luca.sanitizer import FX_DEAL_KEYWORD_RE, extract_fx_exchange_details
from bank2luca.tabular import fold_turkish, parse_turkish_decimal

AKPOS_KS_RE = re.compile(r"\bKS\s*:\s*([0-9][0-9.,]*)\s*(?:TL|TRY)?\b", re.IGNORECASE)
MASKED_CARD_RE = re.compile(r"\b\d{4}\*{4,8}\d{4}\b")
LOAN_NUMBER_RE = re.compile(r"\b(\d{5,})\b")
GOND_BANK_CODE_RE = re.compile(
    r"(?:g[öo]nd\.?\s*bank\.?\s*kodu|bank\.?\s*kodu|banka\s*kodu)\s*[:=]\s*(\d{1,4})",
    re.IGNORECASE,
)
CUSTOMER_EKNO_RE = re.compile(r"\b\d{5,}-\d{1,5}\b")
DASHED_TCMB_CODE_RE = re.compile(r"-(\d{4})-\d{4,6}-")
TWO_DP = Decimal("0.01")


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
)


def is_fx_deal_description(text: str) -> bool:
    """Açıklamanın döviz alış/satış/efektif/kambiyo/arbitraj işlemi olup olmadığını döndürür."""
    return bool(text and FX_DEAL_KEYWORD_RE.search(text))


def _has_virman_exclusion(text: str) -> bool:
    folded = fold_turkish(text or "")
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
    return any(match_bank_by_iban(iban, chart) is None for iban in ibans)


def is_self_company_virman_text(
    text: str,
    own_company_name: str,
    counterparty: str = "",
    *,
    chart: ChartOfAccounts | None = None,
) -> bool:
    """Güçlü virman sinyali varsa ve maaş/POS/masraf/3. parti çelişkisi yoksa True döndürür."""
    if _has_virman_exclusion(text):
        return False
    if _has_third_party_iban(text, chart):
        return False
    if _has_explicit_virman_keyword(text):
        return True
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
    return True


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
) -> MatchDecision | None:
    bank_tokens: set[str] = set()
    tcmb_token = extract_tcmb_bank_token(description)
    if tcmb_token:
        bank_tokens.add(tcmb_token)
    elif _has_explicit_virman_keyword(description):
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
    # En uzun sonekten (6 -> 3) başlayarak tekil eşleşen açık 102.* hesabını seç.
    for width in (6, 5, 4, 3):
        width_suffixes = {s for s in suffixes if len(s) == width}
        if not width_suffixes:
            continue
        hits: list[AccountInfo] = []
        for acc in pool:
            acc_digits = re.findall(r"\d{3,16}", f"{acc.code} {acc.name}")
            if any(
                d == suf or d.endswith(suf) for d in acc_digits for suf in width_suffixes
            ) or any(suf in acc.name for suf in width_suffixes):
                hits.append(acc)
        if len(hits) == 1:
            return hits[0]
    return None


def match_self_company_virman(
    row: StatementRow,
    chart: ChartOfAccounts,
    *,
    own_company_name: str = "",
    bank_account_code: str = "",
    opposite_102_code: str | None = None,
) -> MatchDecision | None:
    """Yalnızca kanıtlı (a/b/c) şirket içi virmanları deterministik `102.*` olarak çözer."""
    if _has_virman_exclusion(row.description) or _has_third_party_iban(row.description, chart):
        return None
    if _has_foreign_counterparty(row.counterparty, own_company_name):
        return None

    target_curr = (row.currency or "TRY").upper()
    open_102 = [a for a in chart.leaf_accounts("102") if a.code != bank_account_code]

    # (a) Karşı 102.* ekstresi veya booked_ledger'dan aynı tarih/tutar zıt yönlü kanıt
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

    # (b) Açıklamada kendi başka 102.* IBAN'ımız veya hesap no sonekimiz eşleşiyorsa
    for iban in extract_ibans(row.description):
        hit = match_bank_by_iban(iban, chart)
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
    own_bank_keys = find_bank_keys_in_text(
        f"{bank_account_code} {chart.name_of(bank_account_code)}"
    )
    suffix_hit = _pick_102_by_account_suffix(
        row.description,
        open_102,
        bank_keys=own_bank_keys or None,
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

    # (c) Yalnızca kendi şirketimiz veya açık virman ibaresi + tekil banka/TCMB kodu
    if not is_self_company_virman_text(
        row.description,
        own_company_name,
        row.counterparty,
        chart=chart,
    ):
        return None
    return _match_virman_by_bank_code(row.description, open_102, target_curr)


FORBIDDEN_770_PERSONNEL_WORDS = (
    "brut",
    "maas",
    "personel",
    "isci",
    "sgk",
    "kidem",
    "ihbar",
    "yemek",
    "yol",
)
BANK_FEE_770_WORDS = ("banka", "komisyon", "masraf", "havale", "eft", "pos", "bsmv")
BANK_FEE_DESC_KEYWORDS = (
    "bsmv",
    "komisyon",
    "taahhude uymama",
    "eft ucret",
    "havale ucret",
    "fast ucret",
    "try uz",
    "hesap isletim",
    "banka masraf",
    "kart aidat",
    "islem ucret",
    "gayrinakdi finansman",
    "teminat mektubu",
    "mektupid",
    "mektubu tahsilat",
    "mektubu komisyon",
    "mektup",
    "bankacilik hizmet",
    "ekspertiz",
    "teminat tesis",
    "erken odeme ucret",
    "p@ket",
    "paket ucret",
)
GUARANTEE_LETTER_FEE_KEYWORDS = (
    "teminat mektubu",
    "mektupid",
    "mektubu tahsilat",
    "mektubu komisyon",
)
POS_COLLECTION_KEYWORDS = (
    "pos satis",
    "pos tahsilat",
    "pos blokesi",
    "uye isyeri",
    "gun sonu pos",
    "sanal pos",
)
INTEREST_INCOME_KEYWORDS = ("faiz", "temdit", "vadeli", "repo", "nemalandirma", "getiri")
WITHHOLDING_KEYWORDS = ("stopaj", "gv stopaj", "gelir vergisi", "fon kesintisi", "vergi")
FINANCING_INTEREST_KEYWORDS = ("ek hesap", "kmh", "kredi faiz", "temerrut faiz")
REFUND_BANK_KEYWORDS = ("giden islemin iadesi", "islemin iadesi")


def is_forbidden_personnel_770(name: str) -> bool:
    """`770.*` hesabının personel/brüt ücret gideri olup olmadığını tespit eder."""
    folded = fold_turkish(name or "")
    if any(word in folded for word in FORBIDDEN_770_PERSONNEL_WORDS):
        return True
    has_ucret = re.search(r"\bucret(?:i|leri|ler)?\b", folded) is not None
    has_bank_word = any(word in folded for word in BANK_FEE_770_WORDS)
    return has_ucret and not has_bank_word


def is_fee_reversal_description(text: str) -> bool:
    """`FAST/EFT ÜCRETİ ... İPTALİ` / iade satırını tespit eder."""
    folded = fold_turkish(text or "")
    has_channel = any(w in folded for w in ("fast", "eft", "havale"))
    has_fee = any(w in folded for w in ("ucret", "masraf", "komisyon"))
    has_cancel = any(w in folded for w in ("iptal", "iade"))
    return has_channel and has_fee and has_cancel


def is_bank_fee_description(text: str) -> bool:
    """Açıklamanın banka masrafı/komisyonu/BSMV olup olmadığını belirler."""
    folded = fold_turkish(text or "")
    if "maas" in folded or "personel" in folded:
        return False
    if any(kw in folded for kw in BANK_FEE_DESC_KEYWORDS):
        return True
    return folded.startswith("ucret") or "ucreti" in folded


def is_masked_card_payment_description(text: str) -> bool:
    """Açıklamada maskeli 16 haneli kredi kartı numarası (`9792********6321`) olup olmadığı."""
    return bool(text and MASKED_CARD_RE.search(text))


def is_loan_installment_or_penalty_description(text: str) -> bool:
    """Kredi taksit ödemesi (`Müşteri-EkNo` + `Taksit No`) veya gecikme cezası satırı mı?"""
    folded = fold_turkish(text or "")
    if "gecikme cezasi" in folded and ("taksit" in folded or "proje" in folded):
        return True
    has_cust_ekno = "musteri-ekno" in folded or CUSTOMER_EKNO_RE.search(text or "") is not None
    return has_cust_ekno and "taksit no" in folded


def is_bank_refund_description(text: str) -> bool:
    """`... giden işlemin iadesi / <BANKA>` biçimli iade satırını tespit eder."""
    return any(kw in fold_turkish(text or "") for kw in REFUND_BANK_KEYWORDS)


def _find_unique_leaf(
    chart: ChartOfAccounts,
    prefix: str,
    predicate,
) -> AccountInfo | None:
    matches = [acc for acc in chart.leaf_accounts(prefix) if predicate(acc)]
    return matches[0] if len(matches) == 1 else None


def match_generic_accounting_rule(
    row: StatementRow,
    chart: ChartOfAccounts,
    *,
    bank_account_code: str = "",
    opposite_102_code: str | None = None,
) -> MatchDecision | None:
    """Sabit hesap kodu olmadan mizan yapısına göre genel muhasebe kurallarını uygular."""
    if len(chart) == 0:
        return None
    raw_text = f"{row.description} {row.sanitized_description}".strip()
    folded = fold_turkish(raw_text)

    # 5d: Döviz alım/satım/arbitraj (cross/booked -> IBAN/sonek -> aynı banka tekil karşı döviz)
    fx_dec = _match_fx_transfer_102(
        row,
        chart,
        bank_account_code,
        opposite_102_code=opposite_102_code,
    )
    if fx_dec is not None:
        return fx_dec

    # Vadeli mevduat (Açılış / Kapanış / Temdit Faiz Geliri / Temdit Stopajı)
    td_dec = _match_time_deposit(row, folded, chart, bank_account_code)
    if td_dec is not None:
        return td_dec

    # 5c: Maskeli kredi kartı ödemeleri -> açık 309.* / 329.* / 300.* / 336.*
    card_dec = _match_masked_card_payment(row, raw_text, chart)
    if card_dec is not None:
        return card_dec

    # Kredi numarası ile deterministik 300.* / 400.* eşleştirmesi
    loan_dec = _match_loan_by_number(row, raw_text, folded, chart)
    if loan_dec is not None:
        return loan_dec

    # 5b: Vadeli faiz geliri (642.*), stopaj (193.*), finansman faiz gideri (780.*)
    interest_dec = _match_interest_and_tax(row, folded, chart)
    if interest_dec is not None:
        return interest_dec

    # Katılım/kredi taksit tahsilatı ve proje gecikme cezası
    fin_dec = _match_financing_repayment(row, folded, chart, bank_account_code=bank_account_code)
    if fin_dec is not None:
        return fin_dec

    # 5a: POS tahsilatları (108.*) ve banka/POS masrafları (770.* personel yasak!)
    return _match_pos_and_bank_fees(row, folded, chart)


TIME_DEPOSIT_OPEN_CLOSE_KEYWORDS = (
    "vadeli hesap acilis",
    "vadeli mevduat acilis",
    "vadeli hesap kapanis",
    "vadeli mevduat kapanis",
)
TIME_DEPOSIT_TEMDIT_KEYWORDS = ("vadeli hesap temdit", "vadeli temdit")


def _pick_same_bank_demand_102(
    row: StatementRow,
    chart: ChartOfAccounts,
    bank_account_code: str,
) -> AccountInfo | None:
    if not bank_account_code:
        return None
    bank_keys = find_bank_keys_in_text(f"{bank_account_code} {chart.name_of(bank_account_code)}")
    if not bank_keys:
        return None
    target_curr = (row.currency or "TRY").upper()
    cands = [
        a
        for a in chart.leaf_accounts("102")
        if a.code != bank_account_code
        and account_matches_bank_keys(f"{a.code} {a.name}", bank_keys)
        and (a.currency or "TRY").upper() == target_curr
        and "vadeli" not in fold_turkish(a.name).replace("vadesiz", "")
    ]
    vadesiz = [a for a in cands if "vadesiz" in fold_turkish(a.name)]
    if len(vadesiz) == 1:
        return vadesiz[0]
    return cands[0] if len(cands) == 1 else None


def _match_time_deposit(
    row: StatementRow,
    folded: str,
    chart: ChartOfAccounts,
    bank_account_code: str,
) -> MatchDecision | None:
    if any(kw in folded for kw in TIME_DEPOSIT_OPEN_CLOSE_KEYWORDS):
        demand_acc = _pick_same_bank_demand_102(row, chart, bank_account_code)
        if demand_acc is not None:
            return MatchDecision(
                account_code=demand_acc.code,
                account_name=demand_acc.name,
                source="rule",
                confidence=0.95,
                reason="Vadeli mevduat açılış/kapanış (vadesiz 102)",
                review_required=False,
                rule_id="time_deposit_transfer_102",
            )
    is_temdit = any(kw in folded for kw in TIME_DEPOSIT_TEMDIT_KEYWORDS) or (
        "mevduat" in folded and "temdit" in folded
    )
    if not is_temdit:
        return None
    if row.direction == "in":
        acc = _find_unique_leaf(
            chart,
            "642",
            lambda a: "faiz" in fold_turkish(a.name),
        ) or _find_unique_leaf(chart, "642", lambda _a: True)
        if acc is not None:
            return MatchDecision(
                account_code=acc.code,
                account_name=acc.name,
                source="rule",
                confidence=0.95,
                reason="Vadeli mevduat temdit faiz geliri (642)",
                review_required=False,
                rule_id="interest_income_642",
            )
    if row.direction == "out":
        acc = _find_unique_leaf(
            chart,
            "193",
            lambda a: any(w in fold_turkish(a.name) for w in ("stopaj", "vergi", "pesin")),
        ) or _find_unique_leaf(chart, "193", lambda _a: True)
        if acc is not None:
            return MatchDecision(
                account_code=acc.code,
                account_name=acc.name,
                source="rule",
                confidence=0.95,
                reason="Vadeli mevduat temdit stopajı (193)",
                review_required=False,
                rule_id="withholding_tax_193",
            )
        return MatchDecision(
            account_code=UNMATCHED_FALLBACK_CODE,
            source="unmatched",
            confidence=0.0,
            reason="Vadeli mevduat temdit stopajı — uygun açık 193.* hesabı bulunamadı",
            review_required=True,
            rule_id="withholding_tax_unresolved",
        )
    return None


def _pick_penalty_expense_account(chart: ChartOfAccounts) -> AccountInfo | None:
    acc_780 = _find_unique_leaf(
        chart,
        "780",
        lambda a: any(w in fold_turkish(a.name) for w in ("gecikme", "ceza", "finansman", "faiz")),
    ) or _find_unique_leaf(chart, "780", lambda _a: True)
    if acc_780 is not None:
        return acc_780
    return _find_unique_leaf(
        chart,
        "770",
        lambda a: (
            not is_forbidden_personnel_770(a.name)
            and any(w in fold_turkish(a.name) for w in ("gecikme", "ceza", "banka", "finansman"))
        ),
    )


def _match_financing_repayment(
    row: StatementRow,
    folded: str,
    chart: ChartOfAccounts,
    *,
    bank_account_code: str = "",
) -> MatchDecision | None:
    if row.direction != "out":
        return None
    if "gecikme cezasi" in folded and ("taksit" in folded or "proje" in folded):
        acc = _pick_penalty_expense_account(chart)
        if acc is not None:
            return MatchDecision(
                account_code=acc.code,
                account_name=acc.name,
                source="rule",
                confidence=0.86,
                reason="Taksit gecikme cezası / finansman gideri",
                review_required=True,
                rule_id="financing_penalty_780",
            )
    has_cust_ekno = (
        "musteri-ekno" in folded or CUSTOMER_EKNO_RE.search(row.description or "") is not None
    )
    if "taksit no" in folded and ("hesaptan tahsilat" in folded or has_cust_ekno):
        cands = [*chart.leaf_accounts("300"), *chart.leaf_accounts("400")]
        if bank_account_code:
            bkeys = find_bank_keys_in_text(
                f"{bank_account_code} {chart.name_of(bank_account_code)}"
            )
            by_bank = [a for a in cands if account_matches_bank_keys(f"{a.code} {a.name}", bkeys)]
            if len(by_bank) == 1:
                return MatchDecision(
                    account_code=by_bank[0].code,
                    account_name=by_bank[0].name,
                    source="rule",
                    confidence=0.90,
                    reason="Kredi/finansman taksit ödemesi (banka eşleşmesi)",
                    review_required=True,
                    rule_id="financing_installment_300_400",
                )
        if len(cands) == 1:
            return MatchDecision(
                account_code=cands[0].code,
                account_name=cands[0].name,
                source="rule",
                confidence=0.84,
                reason="Kredi/finansman taksit tahsilatı",
                review_required=True,
                rule_id="financing_installment_300_400",
            )
    return None


def _match_fx_transfer_102(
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
    bank_keys = (
        find_bank_keys_in_text(f"{bank_account_code} {chart.name_of(bank_account_code)}")
        if bank_account_code
        else set()
    )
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
    bank_name = chart.name_of(bank_account_code)
    bank_keys = find_bank_keys_in_text(f"{bank_account_code} {bank_name}")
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
        return try_cands[0] if len(try_cands) == 1 else None
    fx_cands = [a for a in open_102 if (a.currency or "TRY").upper() != "TRY"]
    desc_upper = row.description.upper()
    explicit_fx = [a for a in fx_cands if (a.currency or "").upper() in desc_upper]
    if len(explicit_fx) == 1:
        return explicit_fx[0]
    return fx_cands[0] if len(fx_cands) == 1 else None


def _match_loan_by_number(
    row: StatementRow,
    raw_text: str,
    folded: str,
    chart: ChartOfAccounts,
) -> MatchDecision | None:
    if not any(kw in folded for kw in ("kredi", "taksit")):
        return None
    digit_tokens = [tok for tok in LOAN_NUMBER_RE.findall(raw_text) if len(tok) >= 5]
    if not digit_tokens:
        return None
    loan_leaves = [*chart.leaf_accounts("300"), *chart.leaf_accounts("400")]
    if not loan_leaves:
        return None
    hits: dict[str, tuple[AccountInfo, str]] = {}
    for token in digit_tokens:
        for acc in loan_leaves:
            if token in f"{acc.code} {acc.name}":
                hits[acc.code] = (acc, token)
    if len(hits) != 1:
        return None
    chosen, matched_tok = next(iter(hits.values()))
    return MatchDecision(
        account_code=chosen.code,
        account_name=chosen.name,
        source="rule",
        confidence=0.96,
        reason=f"Kredi numarası eşleşmesi ({matched_tok})",
        review_required=False,
        rule_id="loan_number_match",
    )


def _match_masked_card_payment(
    row: StatementRow,
    raw_text: str,
    chart: ChartOfAccounts,
) -> MatchDecision | None:
    if row.direction != "out":
        return None
    card_match = MASKED_CARD_RE.search(raw_text)
    if not card_match:
        return None
    last4 = card_match.group(0)[-4:]
    candidates = [
        *chart.leaf_accounts("309"),
        *chart.leaf_accounts("329"),
        *chart.leaf_accounts("300"),
        *chart.leaf_accounts("336"),
    ]
    by_last4 = [acc for acc in candidates if last4 in acc.name]
    if len(by_last4) == 1:
        return MatchDecision(
            account_code=by_last4[0].code,
            account_name=by_last4[0].name,
            source="rule",
            confidence=0.94,
            reason=f"Kredi kartı son 4 hane eşleşti ({last4})",
            review_required=False,
            rule_id="masked_card_payment",
        )
    bank_hints = find_bank_keys_in_text(raw_text)
    by_card_bank = [
        acc
        for acc in candidates
        if ("kredi kart" in fold_turkish(acc.name) or "kart" in fold_turkish(acc.name))
        and (not bank_hints or account_matches_bank_keys(f"{acc.code} {acc.name}", bank_hints))
    ]
    if len(by_card_bank) == 1:
        return MatchDecision(
            account_code=by_card_bank[0].code,
            account_name=by_card_bank[0].name,
            source="rule",
            confidence=0.86,
            reason=f"Kredi kartı ödemesi ({last4})",
            review_required=True,
            rule_id="masked_card_payment",
        )
    return None


def _match_interest_and_tax(
    row: StatementRow,
    folded: str,
    chart: ChartOfAccounts,
) -> MatchDecision | None:
    if row.direction == "in" and any(kw in folded for kw in INTEREST_INCOME_KEYWORDS):
        acc = _find_unique_leaf(
            chart,
            "642",
            lambda a: "faiz" in fold_turkish(a.name),
        )
        if acc is not None:
            return MatchDecision(
                account_code=acc.code,
                account_name=acc.name,
                source="rule",
                confidence=0.92,
                reason="Vadeli mevduat / faiz geliri (642)",
                review_required=False,
                rule_id="interest_income_642",
            )
    if (
        row.direction == "out"
        and any(kw in folded for kw in WITHHOLDING_KEYWORDS)
        and any(ctx in folded for ctx in ("stopaj", "faiz", "vadeli", "temdit", "mevduat", "fon"))
    ):
        acc = _find_unique_leaf(
            chart,
            "193",
            lambda a: any(w in fold_turkish(a.name) for w in ("stopaj", "vergi", "pesin")),
        )
        if acc is not None:
            return MatchDecision(
                account_code=acc.code,
                account_name=acc.name,
                source="rule",
                confidence=0.92,
                reason="Faiz / mevduat stopajı (193)",
                review_required=False,
                rule_id="withholding_tax_193",
            )
    if row.direction == "out" and any(kw in folded for kw in FINANCING_INTEREST_KEYWORDS):
        bank_hints = find_bank_keys_in_text(folded)
        by_bank = [
            a
            for a in chart.leaf_accounts("780")
            if account_matches_bank_keys(f"{a.code} {a.name}", bank_hints)
        ]
        chosen = (
            by_bank[0] if len(by_bank) == 1 else _find_unique_leaf(chart, "780", lambda _a: True)
        )
        if chosen is not None:
            return MatchDecision(
                account_code=chosen.code,
                account_name=chosen.name,
                source="rule",
                confidence=0.90,
                reason="Finansman / ek hesap faiz gideri (780)",
                review_required=False,
                rule_id="financing_interest_780",
            )
    return None


def _is_guarantee_letter_fee_description(folded: str) -> bool:
    return any(kw in folded for kw in GUARANTEE_LETTER_FEE_KEYWORDS)


def _match_pos_and_bank_fees(
    row: StatementRow,
    folded: str,
    chart: ChartOfAccounts,
) -> MatchDecision | None:
    if row.direction == "in" and any(kw in folded for kw in POS_COLLECTION_KEYWORDS):
        pos_code = _pick_pos_108_from_chart(chart)
        if pos_code is not None:
            return MatchDecision(
                account_code=pos_code,
                account_name=chart.name_of(pos_code),
                source="rule",
                confidence=0.92,
                reason="POS tahsilatı (108)",
                review_required=False,
                rule_id="pos_collection_108",
            )
    if row.direction == "in" and is_fee_reversal_description(folded):
        rev_code = _pick_comm_770_from_chart(chart)
        if rev_code is not None:
            return MatchDecision(
                account_code=rev_code,
                account_name=chart.name_of(rev_code),
                source="rule",
                confidence=0.92,
                reason="Banka masraf / ücret iptali (770 iade)",
                review_required=False,
                rule_id="bank_fee_reversal_770",
            )
        fallback_fee = _pick_fallback_fee_account(chart)
        if fallback_fee is not None:
            return MatchDecision(
                account_code=fallback_fee.code,
                account_name=fallback_fee.name,
                source="rule",
                confidence=0.75,
                reason="Banka masraf / ücret iptali (genel gider — kontrol önerilir)",
                review_required=True,
                rule_id="bank_fee_reversal_770",
            )
    if row.direction == "out" and is_bank_fee_description(folded):
        is_pos_fee = "pos" in folded
        is_letter_fee = _is_guarantee_letter_fee_description(folded)
        comm_code = _pick_comm_770_from_chart(chart)
        if comm_code is not None:
            reason = (
                "Teminat mektubu / banka masrafı (770)"
                if is_letter_fee
                else ("POS komisyonu (770)" if is_pos_fee else "Banka masraf / komisyonu (770)")
            )
            return MatchDecision(
                account_code=comm_code,
                account_name=chart.name_of(comm_code),
                source="rule",
                confidence=0.92,
                reason=reason,
                review_required=False,
                rule_id="guarantee_letter_fee" if is_letter_fee else "bank_fee_770",
            )
        if is_letter_fee:
            fin_acc = _find_unique_leaf(
                chart,
                "780",
                lambda a: any(
                    w in fold_turkish(a.name)
                    for w in ("komisyon", "teminat", "mektup", "banka", "finansman", "masraf")
                ),
            ) or _find_unique_leaf(chart, "780", lambda _a: True)
            if fin_acc is not None:
                return MatchDecision(
                    account_code=fin_acc.code,
                    account_name=fin_acc.name,
                    source="rule",
                    confidence=0.90,
                    reason="Teminat mektubu / finansman masrafı (780)",
                    review_required=False,
                    rule_id="guarantee_letter_fee",
                )
            return MatchDecision(
                account_code=UNMATCHED_FALLBACK_CODE,
                source="unmatched",
                confidence=0.0,
                reason=(
                    "Teminat mektubu / banka masrafı — uygun açık 770.*/780.* alt hesabı bulunamadı"
                ),
                review_required=True,
                rule_id="guarantee_letter_fee_unresolved",
            )
        fallback_fee = _pick_fallback_fee_account(chart)
        if fallback_fee is not None:
            return MatchDecision(
                account_code=fallback_fee.code,
                account_name=fallback_fee.name,
                source="rule",
                confidence=0.72,
                reason="Banka masrafı (genel gider / finansman hesabı — kontrol önerilir)",
                review_required=True,
                rule_id="bank_fee_fallback",
            )
    return None


def _pick_fallback_fee_account(chart: ChartOfAccounts) -> AccountInfo | None:
    """Açık banka masrafı alt hesabı yoksa personel-dışı genel `770.*` veya `780.*` seçer."""
    general_words = ("genel gider", "cesitli gider", "diger gider", "isletme gider", "finansman")
    non_personnel_770 = [
        a for a in chart.leaf_accounts("770") if not is_forbidden_personnel_770(a.name)
    ]
    gen_770 = [
        a for a in non_personnel_770 if any(w in fold_turkish(a.name) for w in general_words)
    ]
    if len(gen_770) == 1:
        return gen_770[0]
    if len(non_personnel_770) == 1:
        return non_personnel_770[0]
    leaf_780 = chart.leaf_accounts("780")
    return leaf_780[0] if len(leaf_780) == 1 else None


def parse_ks_amount(raw: str) -> Decimal | None:
    """`KS:7.96TL`, `KS:1,234.56` veya `KS:1.234,56` tutarını `Decimal` olarak ayrıştırır."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            normalized = cleaned.replace(".", "").replace(",", ".")
        else:
            normalized = cleaned.replace(",", "")
    elif "," in cleaned:
        normalized = cleaned.replace(",", ".")
    else:
        normalized = cleaned
    try:
        value = Decimal(normalized).quantize(TWO_DP, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None
    return value if value > 0 else None


def extract_akpos_ks_amount(text: str) -> Decimal | None:
    """Açıklama içindeki `KS:X.XXTL` komisyon tutarını döndürür."""
    match = AKPOS_KS_RE.search(text or "")
    if not match:
        return None
    return parse_ks_amount(match.group(1))


def is_akpos_row(row: StatementRow, profile_name: str = "") -> bool:
    """Satırın Akbank/Akpos POS giriş hareketi olup olmadığını belirler."""
    if row.direction != "in":
        return False
    if profile_name == "akpos_csv":
        return True
    folded = fold_turkish(f"{row.description} {row.sanitized_description}")
    return "akpos" in folded


def _pick_from_memory(
    memory: MemoryStore,
    chart: ChartOfAccounts,
    prefix: str,
) -> str | None:
    counts: dict[str, int] = {}
    for key, entry in memory.mappings.items():
        if "akpos" not in key:
            continue
        code = str(entry.get("account_code", "")).strip()
        if not code.startswith(prefix):
            continue
        if len(chart) > 0 and (code in chart and is_closed_account(chart.name_of(code))):
            continue
        counts[code] = counts.get(code, 0) + 1
    if not counts:
        return None
    return max(counts, key=lambda c: counts[c])


def _pick_pos_108_from_chart(chart: ChartOfAccounts) -> str | None:
    leaf_108 = chart.leaf_accounts("108")
    if not leaf_108:
        return None
    tier1 = [
        a
        for a in leaf_108
        if (
            "akpos" in fold_turkish(a.name)
            or ("akbank" in fold_turkish(a.name) and "pos" in fold_turkish(a.name))
        )
    ]
    if len(tier1) == 1:
        return tier1[0].code
    tier2 = [
        a
        for a in leaf_108
        if "pos" in fold_turkish(a.name) or "kredi karti" in fold_turkish(a.name)
    ]
    if len(tier2) == 1:
        return tier2[0].code
    if len(leaf_108) == 1:
        return leaf_108[0].code
    return None


def _pick_comm_770_from_chart(chart: ChartOfAccounts) -> str | None:
    leaf_770 = [
        a
        for a in chart.leaf_accounts("770")
        if not is_forbidden_personnel_770(a.name)
        and any(w in fold_turkish(a.name) for w in BANK_FEE_770_WORDS)
    ]
    if not leaf_770:
        return None
    tier1 = [
        a for a in leaf_770 if "pos" in fold_turkish(a.name) and "komisyon" in fold_turkish(a.name)
    ]
    if len(tier1) == 1:
        return tier1[0].code
    tier2 = [
        a
        for a in leaf_770
        if "banka" in fold_turkish(a.name)
        and any(w in fold_turkish(a.name) for w in ("havale", "eft", "komisyon", "masraf"))
    ]
    if len(tier2) == 1:
        return tier2[0].code
    if len(leaf_770) == 1:
        return leaf_770[0].code
    return None


def resolve_akpos_accounts(
    memory: MemoryStore,
    chart: ChartOfAccounts,
    *,
    needs_commission: bool,
) -> tuple[str | None, str | None, list[str]]:
    """AKPOS için açık `108.*` ve `770.*` hesaplarını memory → chart sırasıyla çözer."""
    notes: list[str] = []
    pos_code = _pick_from_memory(memory, chart, "108")
    if pos_code is None and len(chart) > 0:
        pos_code = _pick_pos_108_from_chart(chart)
    if pos_code is None:
        notes.append("AKPOS 108.* POS hesabı bulunamadı — manuel kontrol gerekli")

    comm_code: str | None = None
    if needs_commission:
        comm_code = _pick_from_memory(memory, chart, "770")
        if comm_code is None and len(chart) > 0:
            comm_code = _pick_comm_770_from_chart(chart)
        if comm_code is None:
            notes.append("AKPOS 770.* komisyon hesabı bulunamadı — manuel kontrol gerekli")
    return pos_code, comm_code, notes


def _parse_rule(raw: dict[str, Any], index: int) -> Rule:
    rule_id = str(raw.get("id") or f"rule_{index}").strip()
    name = str(raw.get("name") or rule_id).strip()
    priority = int(raw.get("priority", 100))
    account_code = str(raw.get("account_code", "")).strip()
    account_prefix = str(raw.get("account_prefix", "")).strip()
    role = str(raw.get("role", "")).strip()
    if not account_code and not account_prefix:
        raise ValueError(f"Kuralda account_code veya account_prefix zorunludur: {rule_id!r}")

    direction_raw = str(raw.get("direction", "any")).strip().lower()
    direction = direction_raw if direction_raw in ("in", "out", "any") else "any"
    keywords = tuple(
        fold_turkish(str(item)) for item in raw.get("keywords", []) if str(item).strip()
    )
    return Rule(
        rule_id=rule_id,
        name=name,
        priority=priority,
        account_code=account_code,
        account_prefix=account_prefix,
        role=role,
        direction=direction,  # type: ignore[arg-type]
        keywords=keywords,
        regex=str(raw.get("regex", "")).strip(),
        description_template=str(raw.get("description_template", "")).strip(),
        confidence=float(raw.get("confidence", 0.85)),
        review_required=bool(raw.get("review_required", False)),
        min_amount=parse_turkish_decimal(raw.get("min_amount")),
        max_amount=parse_turkish_decimal(raw.get("max_amount")),
    )


def load_rules_from_data(data: dict[str, Any]) -> list[Rule]:
    """Sözlük yapısındaki kural listesini öncelik sırasıyla `Rule` nesnelerine çevirir."""
    raw_rules = data.get("rules", [])
    rules = [_parse_rule(item, idx) for idx, item in enumerate(raw_rules, start=1)]
    return sorted(rules, key=lambda r: (r.priority, r.rule_id))


def load_rules_file(path: Path) -> list[Rule]:
    """Belirli bir TOML dosyasından kuralları yükler."""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return load_rules_from_data(data)


def load_effective_rules(local_rules_path: Path | None = None) -> list[Rule]:
    """Varsayılan gömülü kuralları ve varsa yerel kuralları birleştirir.

    Aynı `rule_id` değerine sahip yerel kurallar varsayılan kuralı ezer.
    """
    merged: dict[str, Rule] = {}
    for rule in load_rules_from_data(load_default_rules_data()):
        merged[rule.rule_id] = rule
    if local_rules_path and local_rules_path.is_file():
        for rule in load_rules_file(local_rules_path):
            merged[rule.rule_id] = rule
    return sorted(merged.values(), key=lambda r: (r.priority, r.rule_id))


def _amount_in_range(amount: Decimal, rule: Rule) -> bool:
    if rule.min_amount is not None and amount < rule.min_amount:
        return False
    return not (rule.max_amount is not None and amount > rule.max_amount)


def _rule_matches_text(folded_text: str, raw_text: str, rule: Rule) -> bool:
    if not rule.keywords and not rule.regex:
        return False
    if rule.keywords and any(kw in folded_text for kw in rule.keywords):
        return True
    if rule.regex:
        try:
            return re.search(rule.regex, raw_text, flags=re.IGNORECASE) is not None
        except re.error:
            return False
    return False


def _resolve_rule_account(
    rule: Rule,
    chart: ChartOfAccounts | None,
) -> tuple[str, str, bool]:
    """Kural için sabit kodu veya mizan üzerinden güvenli rol tabanlı açık hesabı döndürür."""
    if rule.account_code:
        acc_name = chart.name_of(rule.account_code) if chart is not None else ""
        return rule.account_code, acc_name, True
    if chart is None or len(chart) == 0 or not rule.account_prefix:
        return UNMATCHED_FALLBACK_CODE, "", False
    if rule.role == "bank_fee" and rule.account_prefix == "770":
        code = _pick_comm_770_from_chart(chart)
        return (code, chart.name_of(code), True) if code else (UNMATCHED_FALLBACK_CODE, "", False)
    if rule.role == "pos" and rule.account_prefix == "108":
        code = _pick_pos_108_from_chart(chart)
        return (code, chart.name_of(code), True) if code else (UNMATCHED_FALLBACK_CODE, "", False)
    leaf = _find_unique_leaf(chart, rule.account_prefix, lambda _a: True)
    if leaf is not None:
        return leaf.code, leaf.name, True
    return UNMATCHED_FALLBACK_CODE, "", False


class RulesEngine:
    """Banka hareketlerini öncelikli kural listesine göre sınıflandırır."""

    def __init__(self, rules: Sequence[Rule]) -> None:
        self.rules = sorted(rules, key=lambda r: (r.priority, r.rule_id))

    @classmethod
    def from_workspace(cls, local_rules_path: Path | None = None) -> RulesEngine:
        """Gömülü ve opsiyonel yerel kurallarla motor oluşturur."""
        return cls(load_effective_rules(local_rules_path))

    def match(
        self,
        row: StatementRow,
        chart: ChartOfAccounts | None = None,
    ) -> MatchDecision | None:
        """İlk eşleşen kuralı `MatchDecision` olarak döndürür; yoksa `None`."""
        raw_text = f"{row.counterparty} {row.description} {row.sanitized_description}".strip()
        folded = fold_turkish(raw_text)
        abs_amount = row.abs_amount

        for rule in self.rules:
            if rule.direction != "any" and rule.direction != row.direction:
                continue
            if not _amount_in_range(abs_amount, rule):
                continue
            if not _rule_matches_text(folded, raw_text, rule):
                continue
            code, acc_name, resolved = _resolve_rule_account(rule, chart)
            if resolved:
                return MatchDecision(
                    account_code=code,
                    account_name=acc_name,
                    source="rule",
                    confidence=rule.confidence,
                    reason=f"Kural eşleşti: {rule.name}",
                    review_required=rule.review_required,
                    rule_id=rule.rule_id,
                )
            if rule.role == "virman":
                # Virman karşı 102.* kesin çözülemiyorsa tembel 999.99.999 mesajı üretme.
                continue
            return MatchDecision(
                account_code=UNMATCHED_FALLBACK_CODE,
                source="unmatched",
                confidence=0.0,
                reason=(
                    f"Kural eşleşti ({rule.name}) ancak uygun "
                    f"{rule.account_prefix}.* alt hesabı bulunamadı"
                ),
                review_required=True,
                rule_id=rule.rule_id,
            )
        return None
