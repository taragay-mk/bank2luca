"""TOML tabanlı kural motoru (`default_rules.toml` + opsiyonel yerel kurallar)."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Any

from bank2luca.accounting_rules import (
    extract_akpos_ks_amount,
    extract_tcmb_bank_token,
    find_unique_leaf,
    is_akpos_row,
    is_bank_fee_description,
    is_bank_refund_description,
    is_fee_reversal_description,
    is_forbidden_personnel_770,
    is_fx_deal_description,
    is_loan_installment_or_penalty_description,
    is_masked_card_payment_description,
    is_self_company_virman_text,
    match_generic_accounting_rule,
    match_self_company_virman,
    parse_ks_amount,
    pick_comm_770_from_chart,
    pick_interest_income_642_account,
    pick_payroll_335_account,
    pick_pos_108_from_chart,
    pick_withholding_193_account,
    resolve_akpos_accounts,
)
from bank2luca.assets import load_default_rules_data
from bank2luca.chart import ChartOfAccounts
from bank2luca.memory import MemoryStore
from bank2luca.models import UNMATCHED_FALLBACK_CODE, MatchDecision, Rule, StatementRow
from bank2luca.tabular import fold_turkish, parse_turkish_decimal

__all__ = [
    "RulesEngine",
    "extract_akpos_ks_amount",
    "extract_tcmb_bank_token",
    "is_akpos_row",
    "is_bank_fee_description",
    "is_bank_refund_description",
    "is_fee_reversal_description",
    "is_forbidden_personnel_770",
    "is_fx_deal_description",
    "is_loan_installment_or_penalty_description",
    "is_masked_card_payment_description",
    "is_self_company_virman_text",
    "load_effective_rules",
    "load_rules_file",
    "load_rules_from_data",
    "match_generic_accounting_rule",
    "match_self_company_virman",
    "parse_ks_amount",
    "pick_interest_income_642_account",
    "pick_payroll_335_account",
    "pick_withholding_193_account",
    "resolve_akpos_accounts",
]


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


def _read_toml_file(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"TOML kural dosyası okunamadı ({path}): {exc}") from exc


def _extract_virman_tags_from_data(data: dict[str, Any]) -> tuple[str, ...]:
    virman_cfg = data.get("virman", {})
    if not isinstance(virman_cfg, dict):
        return ()
    raw_tags = virman_cfg.get("tags", [])
    if not isinstance(raw_tags, list):
        return ()
    seen: dict[str, None] = {}
    for item in raw_tags:
        folded = fold_turkish(str(item)).strip()
        if folded:
            seen.setdefault(folded, None)
    return tuple(seen)


def _merge_rules_with_local(local_data: dict[str, Any] | None) -> list[Rule]:
    merged: dict[str, Rule] = {}
    for rule in load_rules_from_data(load_default_rules_data()):
        merged[rule.rule_id] = rule
    if local_data is not None:
        for rule in load_rules_from_data(local_data):
            merged[rule.rule_id] = rule
    return sorted(merged.values(), key=lambda r: (r.priority, r.rule_id))


def load_rules_file(path: Path) -> list[Rule]:
    """Belirli bir TOML dosyasından kuralları yükler."""
    return load_rules_from_data(_read_toml_file(path))


def load_effective_rules_and_virman_tags(
    local_rules_path: Path | None = None,
) -> tuple[list[Rule], tuple[str, ...]]:
    """`rules/local_rules.toml` dosyasını tek sefer okuyup kural ve virman etiketlerini döndürür."""
    local_data = (
        _read_toml_file(local_rules_path)
        if local_rules_path is not None and local_rules_path.is_file()
        else None
    )
    rules = _merge_rules_with_local(local_data)
    tags = _extract_virman_tags_from_data(local_data) if local_data is not None else ()
    return rules, tags


def load_effective_virman_tags(local_rules_path: Path | None = None) -> tuple[str, ...]:
    """Yerel `rules/local_rules.toml` içindeki `[virman].tags` listesini döndürür."""
    _, tags = load_effective_rules_and_virman_tags(local_rules_path)
    return tags


def load_effective_rules(local_rules_path: Path | None = None) -> list[Rule]:
    """Varsayılan gömülü kuralları ve varsa yerel kuralları birleştirir.

    Aynı `rule_id` değerine sahip yerel kurallar varsayılan kuralı ezer.
    """
    rules, _ = load_effective_rules_and_virman_tags(local_rules_path)
    return rules


def _amount_in_range(amount: Decimal, rule: Rule) -> bool:
    if rule.min_amount is not None and amount < rule.min_amount:
        return False
    return not (rule.max_amount is not None and amount > rule.max_amount)


@lru_cache(maxsize=128)
def _compile_rule_regex(pattern: str) -> re.Pattern[str] | None:
    try:
        return re.compile(pattern, flags=re.IGNORECASE)
    except re.error:
        return None


def _rule_matches_text(folded_text: str, raw_text: str, rule: Rule) -> bool:
    if not rule.keywords and not rule.regex:
        return False
    if rule.keywords and any(kw in folded_text for kw in rule.keywords):
        return True
    if rule.regex:
        compiled = _compile_rule_regex(rule.regex)
        return compiled is not None and compiled.search(raw_text) is not None
    return False


def _resolve_role_account(
    rule: Rule,
    chart: ChartOfAccounts,
    *,
    bank_account_code: str,
    description_text: str,
    memory: MemoryStore | None,
) -> tuple[str, str, bool, bool, str] | None:
    role_prefix = (rule.role, rule.account_prefix)
    if role_prefix == ("bank_fee", "770"):
        code = pick_comm_770_from_chart(chart)
        return (code, chart.name_of(code), True, rule.review_required, "") if code else None
    if role_prefix == ("pos", "108"):
        code = pick_pos_108_from_chart(
            chart,
            bank_account_code=bank_account_code,
            description_text=description_text,
            memory=memory,
        )
        return (code, chart.name_of(code), True, rule.review_required, "") if code else None
    if role_prefix == ("withholding_tax", "193"):
        acc = pick_withholding_193_account(
            chart,
            bank_account_code=bank_account_code,
            description_text=description_text,
            memory=memory,
        )
        return (acc.code, acc.name, True, rule.review_required, "") if acc else None
    if role_prefix == ("interest_income", "642"):
        acc = pick_interest_income_642_account(
            chart,
            bank_account_code=bank_account_code,
            description_text=description_text,
            memory=memory,
        )
        return (acc.code, acc.name, True, rule.review_required, "") if acc else None
    if role_prefix == ("payroll", "335"):
        acc, needs_review, note = pick_payroll_335_account(
            chart,
            description_text=description_text,
            memory=memory,
        )
        return (
            (acc.code, acc.name, True, (rule.review_required or needs_review), note)
            if acc
            else None
        )
    leaf = find_unique_leaf(chart, rule.account_prefix, lambda _a: True)
    return (leaf.code, leaf.name, True, rule.review_required, "") if leaf else None


def _resolve_rule_account(
    rule: Rule,
    chart: ChartOfAccounts | None,
    *,
    bank_account_code: str = "",
    description_text: str = "",
    memory: MemoryStore | None = None,
) -> tuple[str, str, bool, bool, str]:
    """Kural için sabit kodu veya mizan üzerinden güvenli rol tabanlı açık hesabı döndürür."""
    if rule.account_code:
        acc_name = chart.name_of(rule.account_code) if chart is not None else ""
        return rule.account_code, acc_name, True, rule.review_required, ""
    if chart is None or len(chart) == 0 or not rule.account_prefix:
        return UNMATCHED_FALLBACK_CODE, "", False, True, ""
    resolved = _resolve_role_account(
        rule,
        chart,
        bank_account_code=bank_account_code,
        description_text=description_text,
        memory=memory,
    )
    return resolved if resolved is not None else (UNMATCHED_FALLBACK_CODE, "", False, True, "")


_PRIVATE_INSURANCE_KEYWORDS = ("sigorta", "police", "kasko", "ferdi kaza", "trafik", "zeyil")


def _is_private_insurance_not_sgk(folded: str, rule_id: str) -> bool:
    if rule_id != "sgk_odeme":
        return False
    if "sgk" in folded or "sosyal guvenlik" in folded:
        return False
    return any(kw in folded for kw in _PRIVATE_INSURANCE_KEYWORDS)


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
        *,
        bank_account_code: str = "",
        memory: MemoryStore | None = None,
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
            if _is_private_insurance_not_sgk(folded, rule.rule_id):
                continue
            code, acc_name, resolved, needs_review, extra_note = _resolve_rule_account(
                rule,
                chart,
                bank_account_code=bank_account_code,
                description_text=raw_text,
                memory=memory,
            )
            if resolved:
                reason = f"Kural eşleşti: {rule.name}"
                if extra_note:
                    reason = f"{reason} ({extra_note})"
                return MatchDecision(
                    account_code=code,
                    account_name=acc_name,
                    source="rule",
                    confidence=rule.confidence,
                    reason=reason,
                    review_required=needs_review,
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
