"""TOML tabanlı kural motoru (`default_rules.toml` + opsiyonel yerel kurallar)."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path
from typing import Any

from bank2luca.assets import load_default_rules_data
from bank2luca.models import MatchDecision, Rule, StatementRow
from bank2luca.tabular import fold_turkish, parse_turkish_decimal


def _parse_rule(raw: dict[str, Any], index: int) -> Rule:
    rule_id = str(raw.get("id") or f"rule_{index}").strip()
    name = str(raw.get("name") or rule_id).strip()
    priority = int(raw.get("priority", 100))
    account_code = str(raw.get("account_code", "")).strip()
    if not account_code:
        raise ValueError(f"Kuralda account_code boş olamaz: {rule_id!r}")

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


class RulesEngine:
    """Banka hareketlerini öncelikli kural listesine göre sınıflandırır."""

    def __init__(self, rules: Sequence[Rule]) -> None:
        self.rules = sorted(rules, key=lambda r: (r.priority, r.rule_id))

    @classmethod
    def from_workspace(cls, local_rules_path: Path | None = None) -> RulesEngine:
        """Gömülü ve opsiyonel yerel kurallarla motor oluşturur."""
        return cls(load_effective_rules(local_rules_path))

    def match(self, row: StatementRow) -> MatchDecision | None:
        """İlk eşleşen kuralı `MatchDecision` olarak döndürür; yoksa `None`."""
        raw_text = f"{row.counterparty} {row.description} {row.sanitized_description}".strip()
        folded = fold_turkish(raw_text)
        abs_amount = row.abs_amount

        for rule in self.rules:
            if rule.direction != "any" and rule.direction != row.direction:
                continue
            if not _amount_in_range(abs_amount, rule):
                continue
            if _rule_matches_text(folded, raw_text, rule):
                return MatchDecision(
                    account_code=rule.account_code,
                    source="rule",
                    confidence=rule.confidence,
                    reason=f"Kural eşleşti: {rule.name}",
                    review_required=rule.review_required,
                    rule_id=rule.rule_id,
                )
        return None
