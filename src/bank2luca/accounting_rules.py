"""Banka-bağımsız muhasebe kuralları (vadeli, kredi, kart, faiz, POS, masraf)."""

from __future__ import annotations

import re

from bank2luca.bank_account_selectors import (
    BANK_FEE_770_WORDS,
    FORBIDDEN_770_PERSONNEL_WORDS,
    extract_akpos_ks_amount,
    find_unique_leaf,
    is_akpos_row,
    is_forbidden_personnel_770,
    parse_ks_amount,
    pick_comm_770_from_chart,
    pick_fallback_fee_account,
    pick_interest_income_642_account,
    pick_payroll_335_account,
    pick_pos_108_from_chart,
    pick_pos_maintenance_account,
    pick_withholding_193_account,
    resolve_akpos_accounts,
)
from bank2luca.bank_registry import account_matches_bank_keys, find_bank_keys_in_text
from bank2luca.chart import ChartOfAccounts
from bank2luca.memory import MemoryStore
from bank2luca.models import UNMATCHED_FALLBACK_CODE, AccountInfo, MatchDecision, StatementRow
from bank2luca.tabular import fold_turkish
from bank2luca.virman_rules import (
    extract_tcmb_bank_token,
    is_fx_deal_description,
    is_self_company_virman_text,
    match_fx_transfer_102,
    match_self_company_virman,
)

__all__ = [
    "BANK_FEE_770_WORDS",
    "FORBIDDEN_770_PERSONNEL_WORDS",
    "extract_akpos_ks_amount",
    "extract_tcmb_bank_token",
    "find_unique_leaf",
    "is_akpos_row",
    "is_bank_fee_description",
    "is_bank_refund_description",
    "is_fee_reversal_description",
    "is_forbidden_personnel_770",
    "is_fx_deal_description",
    "is_loan_installment_or_penalty_description",
    "is_masked_card_payment_description",
    "is_self_company_virman_text",
    "match_generic_accounting_rule",
    "match_self_company_virman",
    "parse_ks_amount",
    "pick_comm_770_from_chart",
    "pick_interest_income_642_account",
    "pick_payroll_335_account",
    "pick_pos_108_from_chart",
    "pick_pos_maintenance_account",
    "pick_withholding_193_account",
    "resolve_akpos_accounts",
]


MASKED_CARD_RE = re.compile(r"\b\d{4}\*{4,8}\d{4}\b")


LOAN_NUMBER_RE = re.compile(r"\b(\d{5,})\b")


CUSTOMER_EKNO_RE = re.compile(r"\b\d{5,}-\d{1,5}\b")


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
    "mektubu",
    "gayrinakdi",
)


POS_COLLECTION_KEYWORDS = (
    "pos satis",
    "pos tahsilat",
    "pos blokesi",
    "uye isyeri",
    "gun sonu pos",
    "sanal pos",
)


INTEREST_INCOME_KEYWORDS = ("faiz", "temdit", "vadeli", "nemalandirma", "getiri")
_INTEREST_REPO_RE = re.compile(r"\brepo\b")


def _matches_interest_income_text(folded: str) -> bool:
    if any(kw in folded for kw in INTEREST_INCOME_KEYWORDS):
        return True
    if "antrepo" in folded:
        return False
    return _INTEREST_REPO_RE.search(folded) is not None


WITHHOLDING_KEYWORDS = ("stopaj", "gv stopaj", "gelir vergisi", "fon kesintisi", "vergi")


FINANCING_INTEREST_KEYWORDS = ("ek hesap", "kmh", "kredi faiz", "temerrut faiz")


REFUND_BANK_KEYWORDS = ("giden islemin iadesi", "islemin iadesi")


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
    """Açıklamada maskeli 16 haneli kredi kartı numarası (`0000********1234`) olup olmadığı."""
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


def match_generic_accounting_rule(
    row: StatementRow,
    chart: ChartOfAccounts,
    *,
    bank_account_code: str = "",
    opposite_102_code: str | None = None,
    memory: MemoryStore | None = None,
) -> MatchDecision | None:
    """Sabit hesap kodu olmadan mizan yapısına göre genel muhasebe kurallarını uygular."""
    if len(chart) == 0:
        return None
    raw_text = f"{row.description} {row.sanitized_description}".strip()
    folded = fold_turkish(raw_text)

    # 5d: Döviz alım/satım/arbitraj (cross/booked -> IBAN/sonek -> aynı banka tekil karşı döviz)
    fx_dec = match_fx_transfer_102(
        row,
        chart,
        bank_account_code,
        opposite_102_code=opposite_102_code,
    )
    if fx_dec is not None:
        return fx_dec

    # Vadeli mevduat (Açılış / Kapanış / Temdit Faiz Geliri / Temdit Stopajı)
    td_dec = _match_time_deposit(row, folded, chart, bank_account_code, memory=memory)
    if td_dec is not None:
        return td_dec

    # 5c: Maskeli kredi kartı ödemeleri -> açık 309.* / 329.* / 300.* / 336.*
    card_dec = _match_masked_card_payment(
        row,
        raw_text,
        chart,
        bank_account_code=bank_account_code,
    )
    if card_dec is not None:
        return card_dec

    # Kredi numarası ile deterministik 300.* / 400.* eşleştirmesi
    loan_dec = _match_loan_by_number(row, raw_text, folded, chart)
    if loan_dec is not None:
        return loan_dec

    # Personel icra kesintisi ödemesi -> 369.* (vergi dairesi kuralından ÖNCE)
    icra_dec = _match_payroll_icra_369(row, folded, chart)
    if icra_dec is not None:
        return icra_dec

    # Bakanlık yetki belgesi / harç tahsilatı -> açık 770.* (vergi resim harçlar)
    permit_dec = _match_permit_fee_770(row, folded, chart)
    if permit_dec is not None:
        return permit_dec

    # 5b: Vadeli faiz geliri (642.*), stopaj (193.*), finansman faiz gideri (780.*)
    interest_dec = _match_interest_and_tax(
        row,
        folded,
        chart,
        bank_account_code=bank_account_code,
        memory=memory,
    )
    if interest_dec is not None:
        return interest_dec

    # Katılım/kredi taksit tahsilatı ve proje gecikme cezası
    fin_dec = _match_financing_repayment(row, folded, chart, bank_account_code=bank_account_code)
    if fin_dec is not None:
        return fin_dec

    # 5a: POS tahsilatları (108.*), POS bakım/ÖKC (780.*/770.*), teminat mektubu ve banka masrafları
    return _match_pos_and_bank_fees(
        row,
        folded,
        chart,
        bank_account_code=bank_account_code,
        memory=memory,
    )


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
    bank_keys = chart.detect_account_bank_keys(bank_account_code)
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
    *,
    memory: MemoryStore | None = None,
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
        acc = pick_interest_income_642_account(
            chart,
            bank_account_code=bank_account_code,
            description_text=folded,
            memory=memory,
        )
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
        acc = pick_withholding_193_account(
            chart,
            bank_account_code=bank_account_code,
            description_text=folded,
            memory=memory,
        )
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
    acc_780 = find_unique_leaf(
        chart,
        "780",
        lambda a: any(w in fold_turkish(a.name) for w in ("gecikme", "ceza", "finansman", "faiz")),
    ) or find_unique_leaf(chart, "780", lambda _a: True)
    if acc_780 is not None:
        return acc_780
    return find_unique_leaf(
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
            bkeys = chart.detect_account_bank_keys(bank_account_code)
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
    *,
    bank_account_code: str = "",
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
    bank_hints = find_bank_keys_in_text(raw_text) or (
        chart.detect_account_bank_keys(bank_account_code) if bank_account_code else set()
    )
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
    if bank_hints:
        by_309_bank = [
            acc
            for acc in chart.leaf_accounts("309")
            if account_matches_bank_keys(f"{acc.code} {acc.name}", bank_hints)
        ]
        if len(by_309_bank) == 1:
            return MatchDecision(
                account_code=by_309_bank[0].code,
                account_name=by_309_bank[0].name,
                source="rule",
                confidence=0.84,
                reason=f"Kredi kartı ödemesi (bankanın tekil 309.* hesabı, {last4})",
                review_required=True,
                rule_id="masked_card_payment",
            )
    return None


def _match_interest_and_tax(
    row: StatementRow,
    folded: str,
    chart: ChartOfAccounts,
    *,
    bank_account_code: str = "",
    memory: MemoryStore | None = None,
) -> MatchDecision | None:
    if row.direction == "in" and _matches_interest_income_text(folded):
        acc = pick_interest_income_642_account(
            chart,
            bank_account_code=bank_account_code,
            description_text=folded,
            memory=memory,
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
        acc = pick_withholding_193_account(
            chart,
            bank_account_code=bank_account_code,
            description_text=folded,
            memory=memory,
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
            by_bank[0] if len(by_bank) == 1 else find_unique_leaf(chart, "780", lambda _a: True)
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


_POS_COLLECTION_EXCLUSIONS = (
    "komisyon",
    "bakim",
    "ucret",
    "iptal",
    "iade",
    "yazilim",
    "donanim",
    "okc",
)
_POS_MAINTENANCE_KEYWORDS = (
    "pos yazilim",
    "donanim bakim",
    "pos bakim ucret",
    "okc hizmet",
)


def _is_pos_collection_text(folded: str) -> bool:
    if any(ex in folded for ex in _POS_COLLECTION_EXCLUSIONS):
        return False
    if any(kw in folded for kw in POS_COLLECTION_KEYWORDS):
        return True
    return "pos" in folded and any(kw in folded for kw in ("batch", "satis islem", "satis"))


def _match_pos_collection(
    folded: str,
    chart: ChartOfAccounts,
    *,
    bank_account_code: str = "",
    memory: MemoryStore | None = None,
) -> MatchDecision | None:
    if not _is_pos_collection_text(folded):
        return None
    pos_code = pick_pos_108_from_chart(
        chart,
        bank_account_code=bank_account_code,
        description_text=folded,
        memory=memory,
    )
    if pos_code is None:
        return None
    return MatchDecision(
        account_code=pos_code,
        account_name=chart.name_of(pos_code),
        source="rule",
        confidence=0.92,
        reason="POS tahsilatı (108)",
        review_required=False,
        rule_id="pos_collection_108",
    )


def _match_pos_maintenance_fee(
    folded: str,
    chart: ChartOfAccounts,
    *,
    memory: MemoryStore | None = None,
) -> MatchDecision | None:
    if not any(kw in folded for kw in _POS_MAINTENANCE_KEYWORDS):
        return None
    acc = pick_pos_maintenance_account(chart, memory=memory)
    if acc is None:
        return None
    return MatchDecision(
        account_code=acc.code,
        account_name=acc.name,
        source="rule",
        confidence=0.92,
        reason="POS yazılım/donanım bakım veya ÖKC hizmet bedeli",
        review_required=False,
        rule_id="pos_maintenance_fee",
    )


def _match_guarantee_letter_fee(
    row: StatementRow,
    chart: ChartOfAccounts,
) -> MatchDecision:
    review_req = row.direction == "in"
    fin_acc = find_unique_leaf(
        chart,
        "780",
        lambda a: any(
            w in fold_turkish(a.name)
            for w in ("komisyon", "teminat", "mektup", "banka", "finansman", "masraf")
        ),
    ) or find_unique_leaf(chart, "780", lambda _a: True)
    if fin_acc is not None:
        return MatchDecision(
            account_code=fin_acc.code,
            account_name=fin_acc.name,
            source="rule",
            confidence=0.90,
            reason="Teminat mektubu / finansman masrafı (780)",
            review_required=review_req,
            rule_id="guarantee_letter_fee",
        )
    comm_code = pick_comm_770_from_chart(chart)
    if comm_code is not None:
        return MatchDecision(
            account_code=comm_code,
            account_name=chart.name_of(comm_code),
            source="rule",
            confidence=0.88,
            reason="Teminat mektubu / banka masrafı (770)",
            review_required=review_req,
            rule_id="guarantee_letter_fee",
        )
    return MatchDecision(
        account_code=UNMATCHED_FALLBACK_CODE,
        source="unmatched",
        confidence=0.0,
        reason="Teminat mektubu / banka masrafı — uygun açık 780.*/770.* alt hesabı bulunamadı",
        review_required=True,
        rule_id="guarantee_letter_fee_unresolved",
    )


def _match_fee_reversal(folded: str, chart: ChartOfAccounts) -> MatchDecision | None:
    if not is_fee_reversal_description(folded):
        return None
    rev_code = pick_comm_770_from_chart(chart)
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
    fallback_fee = pick_fallback_fee_account(chart)
    if fallback_fee is None:
        return None
    return MatchDecision(
        account_code=fallback_fee.code,
        account_name=fallback_fee.name,
        source="rule",
        confidence=0.75,
        reason="Banka masraf / ücret iptali (genel gider — kontrol önerilir)",
        review_required=True,
        rule_id="bank_fee_reversal_770",
    )


def _match_outgoing_bank_fee(folded: str, chart: ChartOfAccounts) -> MatchDecision | None:
    if not is_bank_fee_description(folded):
        return None
    is_pos_fee = "pos" in folded
    comm_code = pick_comm_770_from_chart(chart)
    if comm_code is not None:
        return MatchDecision(
            account_code=comm_code,
            account_name=chart.name_of(comm_code),
            source="rule",
            confidence=0.92,
            reason="POS komisyonu (770)" if is_pos_fee else "Banka masraf / komisyonu (770)",
            review_required=False,
            rule_id="bank_fee_770",
        )
    fallback_fee = pick_fallback_fee_account(chart)
    if fallback_fee is None:
        return None
    return MatchDecision(
        account_code=fallback_fee.code,
        account_name=fallback_fee.name,
        source="rule",
        confidence=0.72,
        reason="Banka masrafı (genel gider / finansman hesabı — kontrol önerilir)",
        review_required=True,
        rule_id="bank_fee_fallback",
    )


def _match_pos_and_bank_fees(
    row: StatementRow,
    folded: str,
    chart: ChartOfAccounts,
    *,
    bank_account_code: str = "",
    memory: MemoryStore | None = None,
) -> MatchDecision | None:
    if _is_guarantee_letter_fee_description(folded):
        return _match_guarantee_letter_fee(row, chart)
    if row.direction == "in":
        return _match_pos_collection(
            folded,
            chart,
            bank_account_code=bank_account_code,
            memory=memory,
        ) or _match_fee_reversal(folded, chart)
    return _match_pos_maintenance_fee(
        folded,
        chart,
        memory=memory,
    ) or _match_outgoing_bank_fee(folded, chart)


_ICRA_CONTEXT_WORDS = (
    "odeme",
    "kesinti",
    "dosya",
    "daire",
    "maas",
    "personel",
    "para isteme",
    "para aktarimi",
)
_ICRA_OFFICE_WORDS = ("icra dairesi", "icra mudurlugu")
_PERMIT_FEE_CONTEXT_WORDS = ("bakanlig", "ulastirma", "tahsilat", "harc", "odeme")


def _match_payroll_icra_369(
    row: StatementRow,
    folded: str,
    chart: ChartOfAccounts,
) -> MatchDecision | None:
    if "icra" not in folded:
        return None
    if row.direction == "in" and not any(w in folded for w in _ICRA_OFFICE_WORDS):
        return None
    if not any(w in folded for w in _ICRA_CONTEXT_WORDS):
        return None
    acc = find_unique_leaf(chart, "369", lambda a: "icra" in fold_turkish(a.name))
    if acc is None:
        return None
    return MatchDecision(
        account_code=acc.code,
        account_name=acc.name,
        source="rule",
        confidence=0.92,
        reason="Personel icra kesintisi / icra dairesi işlemi (369)",
        review_required=False,
        rule_id="payroll_icra_369",
    )


def _match_permit_fee_770(
    row: StatementRow,
    folded: str,
    chart: ChartOfAccounts,
) -> MatchDecision | None:
    if row.direction != "out" or "yetki belgesi" not in folded:
        return None
    if not any(w in folded for w in _PERMIT_FEE_CONTEXT_WORDS):
        return None
    acc = find_unique_leaf(
        chart,
        "770",
        lambda a: (
            not is_forbidden_personnel_770(a.name)
            and all(w in fold_turkish(a.name) for w in ("vergi", "resim", "harc"))
        ),
    ) or find_unique_leaf(
        chart,
        "770",
        lambda a: not is_forbidden_personnel_770(a.name) and "harc" in fold_turkish(a.name),
    )
    if acc is None:
        return None
    return MatchDecision(
        account_code=acc.code,
        account_name=acc.name,
        source="rule",
        confidence=0.90,
        reason="Yetki belgesi / resmi harç ödemesi (770)",
        review_required=False,
        rule_id="permit_fee_770",
    )
