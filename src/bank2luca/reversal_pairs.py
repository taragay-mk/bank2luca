"""Aynı gün (±1 gün) ters işlem, masraf iptali ve iade çiftlerini eşleştirme modülü."""

from __future__ import annotations

import re
from dataclasses import replace

from bank2luca.luca_writer import quantize_money
from bank2luca.models import MatchDecision, StatementRow
from bank2luca.normalization import extract_distinctive_tokens
from bank2luca.rules_engine import (
    is_bank_fee_description,
    is_bank_refund_description,
    is_fee_reversal_description,
)
from bank2luca.sanitizer import normalize_matching_key

REVERSAL_PREFIX_RE = re.compile(
    r"^\s*(?:ters\s+i[şs]lem|iptal(?:\s+i[şs]lemi)?)\s*[-:]?\s*",
    re.IGNORECASE,
)


def strip_reversal_prefix(text: str) -> str:
    """`TERS İŞLEM -` / `İPTAL` önekini açıklamadan temizler."""
    return REVERSAL_PREFIX_RE.sub("", text or "").strip()


def _is_matching_refund_pair(rev_row: StatementRow, orig_row: StatementRow) -> bool:
    if abs((rev_row.txn_date - orig_row.txn_date).days) > 1 or orig_row.direction != "out":
        return False
    rev_tokens = extract_distinctive_tokens(rev_row.counterparty) if rev_row.counterparty else set()
    orig_tokens = (
        extract_distinctive_tokens(orig_row.counterparty) if orig_row.counterparty else set()
    )
    if rev_tokens and orig_tokens:
        return bool(rev_tokens & orig_tokens)
    rev_ref = rev_row.reference.strip()
    orig_ref = orig_row.reference.strip()
    return bool(rev_ref and orig_ref and rev_ref == orig_ref)


def is_matching_reversal_pair(
    rev_row: StatementRow,
    orig_row: StatementRow,
    *,
    own_company_name: str = "",
) -> bool:
    """İki satırın birbirini sıfırlayan ters işlem / masraf iptal / iade çifti olup olmadığını."""
    if orig_row.direction == rev_row.direction:
        return False
    if (orig_row.currency or "TRY").upper() != (rev_row.currency or "TRY").upper():
        return False
    if abs((rev_row.txn_date - orig_row.txn_date).days) > 1:
        return False
    if quantize_money(orig_row.abs_amount) != quantize_money(rev_row.abs_amount):
        return False
    if (
        rev_row.direction == "in"
        and is_fee_reversal_description(rev_row.description)
        and is_bank_fee_description(orig_row.description)
    ):
        return True
    if rev_row.direction == "in" and is_bank_refund_description(rev_row.description):
        return _is_matching_refund_pair(rev_row, orig_row)
    rev_base_key = normalize_matching_key(
        strip_reversal_prefix(rev_row.description),
        own_company_name=own_company_name,
    )
    orig_key = normalize_matching_key(
        orig_row.description,
        own_company_name=own_company_name,
    )
    return bool(rev_base_key and orig_key and rev_base_key == orig_key)


def partition_reversal_pairs(
    rows: list[StatementRow],
    bank_account_code: str,
    *,
    own_company_name: str = "",
) -> tuple[list[StatementRow], list[tuple[StatementRow, MatchDecision]]]:
    """Aynı gün (±1 gün), aynı tutar, zıt yönlü ters işlem/masraf iptal/iade çiftlerini atlar."""
    rev_indices = [
        i
        for i, r in enumerate(rows)
        if REVERSAL_PREFIX_RE.search(r.description or "")
        or (
            r.direction == "in"
            and (
                is_fee_reversal_description(r.description)
                or is_bank_refund_description(r.description)
            )
        )
    ]
    if not rev_indices:
        return rows, []

    paired_map: dict[int, int] = {}
    used_indices: set[int] = set()
    for rev_idx in rev_indices:
        rev_row = rows[rev_idx]
        for orig_idx, orig_row in enumerate(rows):
            if orig_idx == rev_idx or orig_idx in used_indices or orig_idx in rev_indices:
                continue
            if is_matching_reversal_pair(
                rev_row,
                orig_row,
                own_company_name=own_company_name,
            ):
                paired_map[rev_idx] = orig_idx
                paired_map[orig_idx] = rev_idx
                used_indices.add(rev_idx)
                used_indices.add(orig_idx)
                break

    pending: list[StatementRow] = []
    skipped: list[tuple[StatementRow, MatchDecision]] = []
    for idx, row in enumerate(rows):
        if idx in paired_map:
            partner = rows[paired_map[idx]]
            skipped.append(
                (
                    row,
                    MatchDecision(
                        account_code=bank_account_code,
                        account_name="",
                        source="reversal_pair",
                        confidence=1.0,
                        reason=(
                            f"Aynı gün banka içi ters işlem çifti "
                            f"(Satır {row.row_index} ↔ Satır {partner.row_index}, "
                            "net 0,00 TL) — atlandı"
                        ),
                        review_required=False,
                        rule_id="reversal_pair",
                    ),
                )
            )
            continue
        if idx in rev_indices and REVERSAL_PREFIX_RE.search(row.description or ""):
            stripped_desc = strip_reversal_prefix(row.description)
            stripped_clean = strip_reversal_prefix(row.sanitized_description or stripped_desc)
            pending.append(
                replace(
                    row,
                    description=stripped_desc or row.description,
                    sanitized_description=stripped_clean,
                )
            )
        else:
            pending.append(row)
    return pending, skipped
